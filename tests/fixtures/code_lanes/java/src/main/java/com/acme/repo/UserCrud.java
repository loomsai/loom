package com.acme.repo;

import com.acme.model.User;
import org.springframework.data.repository.CrudRepository;

/** Synthetic interface: the library's CrudRepository by name, not the repository's own. */
public interface UserCrud extends CrudRepository<User, Long>, Comparable<UserCrud> {}
