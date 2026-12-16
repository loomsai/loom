package com.acme.repo;

import com.acme.audit.AuditTagged;

/** Synthetic class: extends a class of its own package and implements an imported
 *  interface. */
public class AuditedRepository<T, ID> extends CachedRepository<T, ID> implements AuditTagged {
    public AuditedRepository(Repository<T, ID> inner) {
        super(inner);
    }

    @Override
    public String auditTag() {
        return "repo";
    }
}
