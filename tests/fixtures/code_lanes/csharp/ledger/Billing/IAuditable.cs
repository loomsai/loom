namespace Ledger.Billing;

/// <summary>Something the audit log records.</summary>
public interface IAuditable
{
    string AuditLine();

    bool Sensitive { get; }
}
