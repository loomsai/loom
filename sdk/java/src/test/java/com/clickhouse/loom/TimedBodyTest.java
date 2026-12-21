package com.clickhouse.loom;

import static org.junit.jupiter.api.Assertions.assertArrayEquals;
import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertSame;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import java.io.IOException;
import java.lang.ref.WeakReference;
import java.net.http.HttpResponse;
import java.net.http.HttpTimeoutException;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.util.List;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.Flow;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicReference;
import org.junit.jupiter.api.Test;

/** Without a socket: what a read past its time does, and what one that ended in time keeps. */
class TimedBodyTest {
  private static final byte[] ANSWER = "{\"found\":true}".getBytes(StandardCharsets.UTF_8);

  /** A subscription that counts what its subscriber asked of it. */
  private static final class Recording implements Flow.Subscription {
    final AtomicInteger requests = new AtomicInteger();
    final AtomicInteger cancels = new AtomicInteger();
    final CountDownLatch cancelled = new CountDownLatch(1);

    @Override
    public void request(long n) {
      requests.incrementAndGet();
    }

    @Override
    public void cancel() {
      cancels.incrementAndGet();
      cancelled.countDown();
    }
  }

  private static TimedBody<byte[]> timed(long millisLeft, AtomicBoolean late) {
    long nanosLeft = TimeUnit.MILLISECONDS.toNanos(millisLeft);
    return new TimedBody<>(HttpResponse.BodySubscribers.ofByteArray(), nanosLeft, late);
  }

  private static Throwable failure(TimedBody<byte[]> body) {
    CompletableFuture<byte[]> read = body.getBody().toCompletableFuture();
    return assertThrows(ExecutionException.class, () -> read.get(5, TimeUnit.SECONDS)).getCause();
  }

  @Test
  void aReadPastItsTimeEndsWithATimeoutAndCancelsItsSubscription() throws Exception {
    AtomicBoolean late = new AtomicBoolean();
    Recording subscription = new Recording();
    TimedBody<byte[]> body = timed(50, late);

    body.onSubscribe(subscription);

    assertTrue(failure(body) instanceof HttpTimeoutException);
    assertTrue(subscription.cancelled.await(5, TimeUnit.SECONDS));
    assertEquals(1, subscription.cancels.get());
    assertTrue(late.get());
  }

  @Test
  void aReadWithNoTimeLeftIsCancelledWhenItsSubscriptionArrives() {
    AtomicBoolean late = new AtomicBoolean();
    Recording subscription = new Recording();
    TimedBody<byte[]> body = timed(0, late);

    assertTrue(body.getBody().toCompletableFuture().isDone());
    assertTrue(failure(body) instanceof HttpTimeoutException);
    assertTrue(late.get());

    body.onSubscribe(subscription);

    assertEquals(1, subscription.cancels.get());
    assertEquals(0, subscription.requests.get());
  }

  @Test
  void aSubscriptionThatArrivesAsTheReadExpiresIsCancelledWithTheFlagSet() throws Exception {
    AtomicBoolean late = new AtomicBoolean();
    AtomicReference<Boolean> lateAtTheFirstCancel = new AtomicReference<>();
    CountDownLatch cancelled = new CountDownLatch(1);
    Flow.Subscription subscription =
        new Flow.Subscription() {
          @Override
          public void request(long n) {}

          @Override
          public void cancel() {
            lateAtTheFirstCancel.compareAndSet(null, late.get());
            cancelled.countDown();
          }
        };
    TimedBody<byte[]> body = timed(50, late);
    // Runs on the thread of the expiry, once it ended the body and before it goes on: the
    // subscription arrives between the two.
    body.getBody().whenComplete((value, failure) -> body.onSubscribe(subscription));

    assertTrue(cancelled.await(5, TimeUnit.SECONDS));
    assertEquals(Boolean.TRUE, lateAtTheFirstCancel.get());
    assertTrue(failure(body) instanceof HttpTimeoutException);
  }

  @Test
  void aReadThatFinishedIsNotCancelledByItsTimer() throws Exception {
    AtomicBoolean late = new AtomicBoolean();
    Recording subscription = new Recording();
    // A second for the read, which a cold runner can take longer than a few milliseconds to end.
    TimedBody<byte[]> body = timed(1000, late);
    // Holds the thread that ends the body until the read's time has passed, before that thread
    // drops the timer: the timer runs on a body that has ended.
    body.getBody()
        .thenRun(
            () -> {
              try {
                subscription.cancelled.await(1500, TimeUnit.MILLISECONDS);
              } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
              }
            });

    body.onSubscribe(subscription);
    body.onNext(List.of(ByteBuffer.wrap(ANSWER)));
    body.onComplete();

    assertArrayEquals(ANSWER, body.getBody().toCompletableFuture().get(5, TimeUnit.SECONDS));
    assertEquals(0, subscription.cancels.get());
    assertFalse(late.get());
  }

  /** Reads a whole answer with an hour left, and returns a weak reference to that read only. */
  private static WeakReference<TimedBody<byte[]>> aFinishedRead() throws Exception {
    TimedBody<byte[]> body = timed(TimeUnit.HOURS.toMillis(1), new AtomicBoolean());
    body.onSubscribe(new Recording());
    body.onNext(List.of(ByteBuffer.wrap(ANSWER)));
    body.onComplete();
    assertArrayEquals(ANSWER, body.getBody().toCompletableFuture().get(5, TimeUnit.SECONDS));
    return new WeakReference<>(body);
  }

  @Test
  void aReadThatFinishedIsNotKeptUntilItsDeadline() throws Exception {
    WeakReference<TimedBody<byte[]>> read = aFinishedRead();

    long giveUp = System.nanoTime() + TimeUnit.SECONDS.toNanos(5);
    while (read.get() != null && System.nanoTime() < giveUp) {
      System.gc();
      Thread.sleep(50);
    }
    assertNull(read.get(), "the timer of a read that ended still holds it");
  }

  @Test
  void aFailureOfTheReadIsPassedOnAsItIs() {
    AtomicBoolean late = new AtomicBoolean();
    Recording subscription = new Recording();
    TimedBody<byte[]> body = timed(30_000, late);
    IOException cut = new IOException("the connection was cut");

    body.onSubscribe(subscription);
    body.onError(cut);

    assertSame(cut, failure(body));
    assertEquals(0, subscription.cancels.get());
    assertFalse(late.get());
  }
}
