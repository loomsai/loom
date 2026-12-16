package com.clickhouse.loom;

import java.util.concurrent.CountDownLatch;
import java.util.concurrent.atomic.AtomicInteger;

/** A store in memory that counts its calls and can be made to fail, for tests. */
final class RecordingStore implements SessionProtectionStore {
  /** What {@link #read} answers; null stands for a value that is neither state. */
  volatile State state = State.CLEAN;

  /** When set, {@link #read} throws it. */
  volatile RuntimeException readFails;

  /** When set, {@link #mark} throws it. */
  volatile RuntimeException markFails;

  /** When set, {@link #mark} throws it: a failure that is not an exception. */
  volatile Error markDies;

  /** True makes {@link #mark} return without changing the state. */
  volatile boolean markChangesNothing;

  /** When set, {@link #mark} counts it down on entry. */
  volatile CountDownLatch insideMark;

  /** When set, {@link #mark} waits for it before it goes on. */
  volatile CountDownLatch releaseMark;

  final AtomicInteger reads = new AtomicInteger();
  final AtomicInteger marks = new AtomicInteger();

  /** Whether the calling thread was interrupted when {@link #mark} last ran. */
  volatile boolean interruptedInMark;

  @Override
  public State read() {
    reads.incrementAndGet();
    if (readFails != null) {
      throw readFails;
    }
    return state;
  }

  @Override
  public void mark() {
    marks.incrementAndGet();
    interruptedInMark = Thread.currentThread().isInterrupted();
    if (insideMark != null) {
      insideMark.countDown();
    }
    if (releaseMark != null) {
      try {
        releaseMark.await();
      } catch (InterruptedException e) {
        throw new IllegalStateException("interrupted while the mark was held");
      }
    }
    if (markDies != null) {
      throw markDies;
    }
    if (markFails != null) {
      throw markFails;
    }
    if (!markChangesNothing) {
      state = State.PROTECTED;
    }
  }
}
