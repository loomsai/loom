package com.acme.repo;

import com.acme.model.User;
import org.springframework.data.repository.*;

/** Synthetic interface: the library's CrudRepository through a `*` import. */
public interface AccountCrud extends CrudRepository<User, Long> {}
