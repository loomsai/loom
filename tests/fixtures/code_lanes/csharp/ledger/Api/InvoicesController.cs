using System;
using Ledger.Billing;
using Microsoft.AspNetCore.Mvc;

namespace Ledger.Api;

[ApiController]
[Route("api/[controller]")]
public class InvoicesController : ControllerBase
{
    private readonly IInvoiceStore _store;

    public InvoicesController(IInvoiceStore store)
    {
        _store = store;
    }

    // Reads one invoice's total.
    [HttpGet("{id:guid}")]
    public ActionResult<decimal> GetTotal(Guid id)
    {
        var invoice = _store.Find(id);
        return invoice is null ? NotFound() : Ok(invoice.Total());
    }

    [HttpPost]
    public IActionResult Create(string customer)
    {
        var invoice = new Invoice(Guid.NewGuid(), customer);
        invoice.Issue();
        _store.Save(invoice);
        return CreatedAtAction(nameof(GetTotal), new { id = invoice.Id }, invoice.Total());
    }
}

public interface IInvoiceStore
{
    Invoice? Find(Guid id);

    void Save(Invoice invoice);
}
