package com.clickhouse.loom;

import java.net.http.HttpResponse;
import java.net.http.HttpTimeoutException;
import java.nio.ByteBuffer;
import java.util.List;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.CompletionStage;
import java.util.concurrent.Flow;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;

/**
 * Reads an answer's body with {@code reader} and ends the read when the call's time is up: the
 * body fails with {@link HttpTimeoutException} and the subscription is cancelled, which makes the
 * runtime's HTTP/1.1 client close the connection. The time is kept by {@link
 * CompletableFuture#orTimeout}, on the runtime's timer thread: the client starts no thread.
 *
 * <p>It takes no lock. The runtime calls {@link #onSubscribe} under a lock that a cancel takes
 * too, so a lock held here around the cancel could leave the timer thread and the runtime's
 * thread waiting on each other. {@link #onSubscribe} stores the subscription and then looks
 * whether the body has ended; the expiry ends the body and then reads the subscription. One of
 * the two always cancels.
 */
final class TimedBody<T> implements HttpResponse.BodySubscriber<T> {
  private final HttpResponse.BodySubscriber<T> reader;
  private final AtomicBoolean late;
  private final CompletableFuture<T> body = new CompletableFuture<>();
  private final CompletableFuture<Void> clock = new CompletableFuture<>();
  private volatile Flow.Subscription subscription;

  /**
   * @param nanosLeft what the call's timeout leaves for the body; zero or less ends the read at
   *     once
   * @param late set when the time is up before the body is whole: the runtime can report that
   *     read as cancelled instead of as timed out
   */
  TimedBody(HttpResponse.BodySubscriber<T> reader, long nanosLeft, AtomicBoolean late) {
    this.reader = reader;
    this.late = late;
    reader
        .getBody()
        .whenComplete(
            (value, failure) -> {
              if (failure != null) {
                body.completeExceptionally(failure);
              } else {
                body.complete(value);
              }
              // Drops the timer, so a call that ended is not kept reachable until its deadline. A
              // normal completion does that on every runtime.
              clock.complete(null);
            });
    if (nanosLeft <= 0) {
      expire();
    } else {
      clock
          .orTimeout(nanosLeft, TimeUnit.NANOSECONDS)
          .whenComplete(
              (none, timedOut) -> {
                if (timedOut != null) {
                  expire();
                }
              });
    }
  }

  /** Ends the body before the cancel, so the runtime sees the timeout first. */
  private void expire() {
    if (body.completeExceptionally(new HttpTimeoutException("the answer did not arrive in time"))) {
      late.set(true);
      Flow.Subscription s = subscription;
      if (s != null) {
        s.cancel();
      }
    }
  }

  @Override
  public CompletionStage<T> getBody() {
    return body;
  }

  @Override
  public void onSubscribe(Flow.Subscription s) {
    subscription = s;
    if (body.isDone()) {
      // With the client's two readers, only the expiry ends a body before its subscription.
      late.set(true);
      s.cancel();
      return;
    }
    reader.onSubscribe(s);
  }

  @Override
  public void onNext(List<ByteBuffer> item) {
    reader.onNext(item);
  }

  @Override
  public void onError(Throwable failure) {
    reader.onError(failure);
  }

  @Override
  public void onComplete() {
    reader.onComplete();
  }
}
