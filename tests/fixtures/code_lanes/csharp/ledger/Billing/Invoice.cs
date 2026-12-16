using System;
using System.Collections.Generic;
using System.Linq;

namespace Ledger.Billing;

public enum InvoiceState
{
    Draft,
    Issued,
    Paid,
}

public readonly record struct Money(decimal Amount, string Currency)
{
    public static Money operator +(Money a, Money b) => new(a.Amount + b.Amount, a.Currency);
}

/// <summary>One line of an invoice.</summary>
public record LineItem(string Sku, int Quantity, decimal UnitPrice);

/// <summary>A bill for a customer, made of line items.</summary>
public sealed class Invoice : Entity, IAuditable
{
    private readonly List<LineItem> _items = new();

    public Invoice(Guid id, string customer) : base(id)
    {
        Customer = customer;
    }

    public string Customer { get; }

    public InvoiceState State { get; private set; } = InvoiceState.Draft;

    public bool Sensitive => Total() > 10_000m;

    public void Add(LineItem item) => _items.Add(item);

    /// <summary>The sum of the lines, checked first.</summary>
    public decimal Total()
    {
        Validate();
        return Subtotal() + Tax(Subtotal());
    }

    private decimal Subtotal() => _items.Sum(i => i.Quantity * i.UnitPrice);

    private static decimal Tax(decimal amount)
    {
        decimal Rate() => 0.2m;
        return amount * Rate();
    }

    public void Issue()
    {
        Validate();
        State = InvoiceState.Issued;
    }

    public override string Describe() => $"invoice {Id} for {Customer}";

    public string AuditLine() => $"{Describe()}: {Total()}";
}
