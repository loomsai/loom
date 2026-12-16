using Ledger.Api;
using Ledger.Billing;

var builder = WebApplication.CreateBuilder(args);
builder.Services.AddControllers();
var app = builder.Build();

app.MapGet("/health", () => Health());
var reports = app.MapGroup("/reports");
reports.MapGet("/daily", () => Daily(DateTime.UtcNow));

app.MapControllers();
app.Run();

static string Health() => "ok";

static string Daily(DateTime day)
{
    var sample = new Invoice(Guid.NewGuid(), "sample");
    return $"{day:yyyy-MM-dd}: {sample.Describe()}";
}
