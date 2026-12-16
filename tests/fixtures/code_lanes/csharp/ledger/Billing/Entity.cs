using System;

namespace Ledger.Billing;

/// <summary>A row the ledger stores, with an id and a check before it is saved.</summary>
public abstract class Entity
{
    protected Entity(Guid id)
    {
        Id = id;
    }

    public Guid Id { get; }

    /// <summary>Throws when the entity cannot be saved.</summary>
    public virtual void Validate()
    {
        if (Id == Guid.Empty)
        {
            throw new InvalidOperationException(Describe());
        }
    }

    public abstract string Describe();
}
