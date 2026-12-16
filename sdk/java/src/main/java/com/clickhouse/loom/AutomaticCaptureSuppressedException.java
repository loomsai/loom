package com.clickhouse.loom;

/**
 * Thrown for a call of a client made by {@link LoomClient#withAutomaticCapture()} once the store
 * reads anything but {@link SessionProtectionStore.State#CLEAN}. Nothing was sent.
 *
 * <p>It is not a {@link LoomException}: the message is fixed and there is no cause.
 */
public final class AutomaticCaptureSuppressedException extends RuntimeException {
  private static final long serialVersionUID = 1L;

  AutomaticCaptureSuppressedException() {
    super("Automatic session capture is suppressed");
  }
}
