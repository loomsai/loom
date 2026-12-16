package com.clickhouse.loom;

/**
 * Thrown when an answer could not be checked for the mirrored mark, when the store did not
 * confirm the protected state, or when a client made by {@link LoomClient#withAutomaticCapture()}
 * holds no store. The answer is withheld.
 *
 * <p>It is not a {@link LoomException} and carries no text of an answer: the message is fixed and
 * there is no cause.
 */
public final class SessionProtectionUnavailableException extends RuntimeException {
  private static final long serialVersionUID = 1L;

  SessionProtectionUnavailableException() {
    super("Session protection state could not be confirmed");
  }
}
