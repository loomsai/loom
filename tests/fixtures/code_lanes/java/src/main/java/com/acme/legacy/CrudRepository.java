package com.acme.legacy;

/** Synthetic interface of another package, named like a library type. */
public interface CrudRepository<T> {
    T loadLegacy(long id);
}
