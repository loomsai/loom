package com.clickhouse.loom;

/**
 * The durable session protection state of one logical conversation.
 *
 * <p>The application owns the store and gives one store to every client of the conversation, the
 * chat memory's client included. The client ships no store.
 *
 * <p>The state only moves from clean to protected; the interface has no reset.
 *
 * <p>The client holds a lock while it calls the store, so neither method calls a Loom client. The
 * client's timeout does not bound the store: a store call that blocks holds that call and every
 * other call of the client and its copies that reads or marks the store.
 */
public interface SessionProtectionStore {
  /** The state a store reads. */
  enum State {
    /** No answer of the conversation carried text of a mirrored source. */
    CLEAN,
    /** One did, or one could not be checked: nothing is sent from the conversation on its own. */
    PROTECTED
  }

  /**
   * The stored state. Throws an unchecked exception for a missing, damaged or unreadable state,
   * and never answers {@link State#CLEAN} for a state it did not find.
   */
  State read();

  /**
   * Returns only after the protected state is durably stored. The client calls it for every
   * flagged answer and for every answer it cannot check, so it succeeds on a state that is
   * already protected.
   */
  void mark();
}
