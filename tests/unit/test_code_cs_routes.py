"""ASP.NET Core routes as `http_route` facets (`cs_routes`): a controller's attribute routes
under its class prefix and tokens, on the attribute's line inside the action's span, and the
minimal APIs' `Map*` calls under their `MapGroup` prefixes."""

from __future__ import annotations

import pytest

pytest.importorskip("tree_sitter_c_sharp")

from server.code.domain.extract.cs_routes import route_facets
from server.code.domain.extract.lang_csharp import parse_csharp

CONTROLLER = b"""using Microsoft.AspNetCore.Mvc;

namespace Ledger.Api;

[ApiController]
[Route("api/[controller]")]
public class InvoicesController : ControllerBase
{
    [HttpGet("{id:int}")]
    public ActionResult<decimal> GetTotal(int id) => 1m;

    [HttpPost]
    public IActionResult Create() => Ok();

    [HttpGet("~/health")]
    public IActionResult Health() => Ok();

    [Route("export")]
    public IActionResult Export() => Ok();

    [AcceptVerbs("GET", "HEAD")]
    public IActionResult Head() => Ok();

    [HttpGet("[action]/{page?}")]
    public Task<IActionResult> ListAllAsync(int page) => null;
}
"""


def _routes(path: str, src: bytes) -> list[tuple[str, int, float]]:
    return [(f.name, f.line, f.confidence) for f in route_facets(parse_csharp(path, src))]


def test_controller_route_and_template_at_the_attribute_line_inside_the_action() -> None:
    pf = parse_csharp("Api/InvoicesController.cs", CONTROLLER)
    (first, *_rest) = route_facets(pf)
    assert (first.kind, first.name, first.ordinal) == ("http_route", "GET /api/invoices/{id}", 1)
    assert (first.line, first.confidence) == (9, 1.0)
    (action,) = [s for s in pf.symbols if s.name == "GetTotal"]
    assert action.start_line <= first.line <= action.end_line


def test_verb_without_a_template_takes_the_class_route() -> None:
    assert ("POST /api/invoices", 12, 1.0) in _routes("Api/InvoicesController.cs", CONTROLLER)


def test_an_absolute_template_ignores_the_class_route() -> None:
    assert ("GET /health", 15, 1.0) in _routes("Api/InvoicesController.cs", CONTROLLER)


def test_a_route_alone_is_any() -> None:
    assert ("ANY /api/invoices/export", 18, 1.0) in _routes("Api/InvoicesController.cs", CONTROLLER)


def test_accept_verbs_gives_one_facet_per_verb() -> None:
    got = _routes("Api/InvoicesController.cs", CONTROLLER)
    assert [r for r in got if r[1] == 21] == [
        ("GET /api/invoices", 21, 1.0),
        ("HEAD /api/invoices", 21, 1.0),
    ]


def test_named_arguments_are_not_templates_or_verbs() -> None:
    src = b"""[Route("[controller]")]
public class WeatherForecastController : ControllerBase
{
    [HttpGet(Name = "GetWeatherForecast")]
    public IEnumerable<WeatherForecast> Get() => null;
}
"""
    assert _routes("WeatherForecastController.cs", src) == [("GET /weatherforecast", 4, 1.0)]
    head = CONTROLLER.replace(
        b'[AcceptVerbs("GET", "HEAD")]', b'[AcceptVerbs("GET", "HEAD", Route = "x")]'
    )
    assert [r for r in _routes("Api/InvoicesController.cs", head) if r[1] == 21] == [
        ("GET /api/invoices/x", 21, 1.0),
        ("HEAD /api/invoices/x", 21, 1.0),
    ]


def test_a_class_that_may_inherit_its_route_keeps_only_absolute_templates() -> None:
    src = b"""[Route("api/[controller]")]
public abstract class ApiBase : ControllerBase
{
    [HttpGet("status")]
    public IActionResult Status() => Ok();

    [HttpGet("/health")]
    public IActionResult Health() => Ok();
}

[Route("api/[controller]")]
public class CrudController<T> : ControllerBase { [HttpGet("{id}")] public T Get(int id) => default; }

public class OrdersController : ApiBase
{
    [HttpGet("list")]
    public IActionResult List() => Ok();

    [HttpGet]
    public IActionResult Index() => Ok();

    [HttpGet("/orders/health")]
    public IActionResult Health() => Ok();
}

public class PingController : Microsoft.AspNetCore.Mvc.Controller, IDisposable
{
    [HttpGet("ping")]
    public IActionResult Ping() => Ok();
}
"""
    # `ApiBase`'s `[Route]` is inherited, so `List` serves `GET /api/orders/list`, not
    # `GET /list`; the base class is the base list's first entry. Each controller derived
    # from an abstract or generic class serves its actions under its own `[controller]`.
    assert _routes("Api/OrdersController.cs", src) == [
        ("GET /health", 7, 1.0),
        ("GET /orders/health", 22, 1.0),
        ("GET /ping", 28, 1.0),
    ]


def test_action_token_drops_async_and_is_lower_cased() -> None:
    got = _routes("Api/InvoicesController.cs", CONTROLLER)
    assert got[-1] == ("GET /api/invoices/listall/{page}", 24, 1.0)
    # the literal segments of a template keep their case
    src = b'[Route("Api/[controller]/[area]")]\nclass OrdersController { [HttpGet("ByCustomer")] void Find() { } }\n'
    assert _routes("A.cs", src) == [("GET /Api/orders/{area}/ByCustomer", 2, 1.0)]


def test_conventional_routing_yields_nothing() -> None:
    src = b"""public class HomeController : Controller
{
    [HttpGet]
    public IActionResult Index() => View();

    public IActionResult About() => View();

    [HttpGet("contact")]
    public IActionResult Contact() => View();
}
"""
    # a verb with no template, in a class with no route, is routed by convention
    assert _routes("Controllers/HomeController.cs", src) == [("GET /contact", 8, 1.0)]


def test_map_get_on_the_app() -> None:
    src = b'var app = WebApplication.Create(args);\napp.MapGet("/health", () => "ok");\n'
    assert _routes("Program.cs", src) == [("GET /health", 2, 1.0)]


def test_map_group_prefixes_a_variable_and_a_chain() -> None:
    src = b"""var api = app.MapGroup("/v2").RequireAuthorization();
api.MapPost("/orders", (Order o) => Save(o));
app.MapGroup("/admin").MapGroup("users").MapDelete("/{id:guid}", Remove);
static class Endpoints
{
    public static void Map(IEndpointRouteBuilder routes)
    {
        var reports = routes.MapGroup("reports");
        reports.MapGet("daily", Daily);
    }

    public static void Other(IEndpointRouteBuilder routes)
    {
        var reports = routes;
        reports.MapGet("/plain", Plain);
    }
}
"""
    # a variable declared again stands for its new value
    assert _routes("Program.cs", src) == [
        ("POST /v2/orders", 2, 1.0),
        ("DELETE /admin/users/{id}", 3, 1.0),
        ("GET /reports/daily", 9, 1.0),
        ("GET /plain", 15, 1.0),
    ]


def test_a_group_passed_in_as_a_parameter_is_skipped() -> None:
    src = b"""var group = app.MapGroup("/v1");
group.MapGet("/a", A);
app.MapGroup("/todos").MapTodosApi();
static void Register(IEndpointRouteBuilder group) { group.MapGet("/b", B); }

public static class TodoEndpoints
{
    public static RouteGroupBuilder MapTodosApi(this RouteGroupBuilder group)
    {
        group.MapGet("/{id}", GetTodo);
        return group;
    }
}
"""
    # the prefix the caller gives a `RouteGroupBuilder` (`/todos`) is not read, and a
    # parameter does not take the prefix of an earlier variable of its name
    assert _routes("Program.cs", src) == [("GET /v1/a", 2, 1.0), ("GET /b", 4, 1.0)]


def test_map_methods_gives_each_listed_verb() -> None:
    src = b"""app.MapMethods("/x", new[] { "PUT", "PATCH" }, Handle);
app.MapMethods("/y", new List<string> { "get" }, Handle);
app.MapMethods("/z", ["DELETE"], Handle);
app.Map("/any", Handle);
"""
    assert _routes("Program.cs", src) == [
        ("PUT /x", 1, 1.0),
        ("PATCH /x", 1, 1.0),
        ("GET /y", 2, 1.0),
        ("DELETE /z", 3, 1.0),
        ("ANY /any", 4, 1.0),
    ]


def test_a_path_that_is_not_a_literal_is_skipped() -> None:
    src = b"""app.MapGet(Paths.Health, H);
app.MapGet($"/v{version}/x", H);
var group = app.MapGroup(Prefix);
group.MapGet("/hidden", H);
[Route(Routes.Base)]
class ItemsController
{
    [HttpGet("relative")]
    void Relative() { }
    [HttpGet("/absolute")]
    void Absolute() { }
    [HttpPut(Routes.Item)]
    void Put() { }
}
"""
    # a class route that is not a literal hides its relative actions, not its absolute ones
    assert _routes("Program.cs", src) == [("GET /absolute", 10, 1.0)]


def test_verbatim_and_raw_strings_are_read() -> None:
    src = b'app.MapGet(@"/verbatim", H);\napp.MapGet("""/raw""", H);\n'
    assert _routes("Program.cs", src) == [("GET /verbatim", 1, 1.0), ("GET /raw", 2, 1.0)]


def test_a_file_keeps_its_first_400_routes() -> None:
    prefixes = "".join(f'[Route("a{i}")]\n' for i in range(10))
    verbs = ", ".join(f'"V{i}"' for i in range(10))
    routes = "".join(f'[Route("b{i}")]\n' for i in range(10))
    src = f"{prefixes}class AController\n{{\n[AcceptVerbs({verbs})]\n{routes}void M() {{ }}\n}}\n"
    # 10 class routes, 10 verbs and 10 method routes name 1,000 routes: verb by verb, each
    # method route under each class route
    assert _routes("AController.cs", src.encode()) == [
        (f"V{v} /a{a}/b{b}", 14 + b, 1.0) for v in range(4) for b in range(10) for a in range(10)
    ]


def test_malformed_attributes_do_not_raise() -> None:
    src = b"""class A
{
    [HttpGet(]
    void M() { }
    [Route()]
    [AcceptVerbs()]
    [HttpPost(template: "named")]
    void N() { }
    [HttpPut(42)]
    void P() { }
}
[Route("ok")]
class B { [HttpGet] void Q() { } }
app.MapGet();
app.MapMethods("/m");
app.MapMethods("/n", Verbs);
"""
    pf = parse_csharp("A.cs", src)
    assert pf.tree.root_node.has_error
    # an attribute with no argument, or one that is not a string, routes nothing
    assert _routes("A.cs", src) == [("POST /named", 7, 1.0), ("GET /ok", 13, 1.0)]
    for end in range(0, len(CONTROLLER) + 1, 97):
        route_facets(parse_csharp("Api/InvoicesController.cs", CONTROLLER[:end]))
