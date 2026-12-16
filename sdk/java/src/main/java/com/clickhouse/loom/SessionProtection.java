package com.clickhouse.loom;

import com.fasterxml.jackson.databind.JsonNode;
import java.util.concurrent.locks.ReentrantLock;

/** The in-memory latch over one {@link SessionProtectionStore}. It only moves to protected. */
final class SessionProtection {
  private final SessionProtectionStore store;
  // Not synchronized: the store does I/O while the lock is held.
  private final ReentrantLock lock = new ReentrantLock();
  private boolean tainted;

  SessionProtection(SessionProtectionStore store) {
    this.store = store;
    try {
      // A Jackson without the mapper's settings fails here and not on the first answer.
      SessionProtectionWalk.decode("{}");
    } catch (LinkageError e) {
      throw new IllegalStateException("a session protection store needs Jackson 2.16 or later", e);
    }
  }

  /**
   * Whether an automatic send is refused. A store that cannot be read, or that reads anything but
   * clean, latches; the store is not read again after that.
   */
  boolean isProtected() {
    lock.lock();
    try {
      if (tainted) {
        return true;
      }
      try {
        if (store.read() != SessionProtectionStore.State.CLEAN) {
          tainted = true;
        }
      } catch (RuntimeException e) {
        tainted = true; // an unreadable state is never read as clean
      }
      return tainted;
    } finally {
      lock.unlock();
    }
  }

  /**
   * Latches first, so no automatic send starts while the store is written, then asks the store to
   * confirm. Every marked answer asks again: nothing is remembered as confirmed. The store's own
   * exception is not passed on.
   */
  void mark() {
    lock.lock();
    try {
      tainted = true;
      SessionProtectionStore.State state;
      try {
        store.mark();
        state = store.read();
      } catch (RuntimeException e) {
        throw new SessionProtectionUnavailableException();
      }
      if (state != SessionProtectionStore.State.PROTECTED) {
        throw new SessionProtectionUnavailableException();
      }
    } finally {
      lock.unlock();
    }
  }

  /** Marks the store for an answer that is withheld, and returns the exception to throw. */
  SessionProtectionUnavailableException refused() {
    try {
      mark();
    } catch (SessionProtectionUnavailableException e) {
      // The answer is withheld whether or not the store confirmed the mark.
    }
    return new SessionProtectionUnavailableException();
  }

  /**
   * Checks one answer for the mirrored mark before any of it reaches the caller, and returns the
   * decoded object, or null for an empty 204 or 304. A marked answer is released only after the
   * store confirms the protected state. An answer that cannot be checked (a body that is not one
   * JSON object in UTF-8, a mark that is not a Boolean, an answer past the walk's limits) marks
   * the store and is withheld. An {@link Error} while the answer is decoded or walked marks the
   * store too and is thrown again.
   */
  JsonNode observe(byte[] body, int status) {
    if (body == null || body.length == 0) {
      if (status == 204 || status == 304) {
        return null;
      }
      throw refused();
    }
    JsonNode value;
    boolean marked;
    try {
      value = SessionProtectionWalk.decodeBody(body);
      if (!value.isObject()) {
        throw new SessionProtectionUnavailableException();
      }
      marked = SessionProtectionWalk.marked(value);
    } catch (RuntimeException e) {
      throw refused();
    } catch (Error e) {
      refused(); // the answer was not checked: the store is marked before the error goes on
      throw e;
    }
    if (marked) {
      mark(); // outside the block above: a mark that fails is not tried twice
    }
    return value;
  }
}
