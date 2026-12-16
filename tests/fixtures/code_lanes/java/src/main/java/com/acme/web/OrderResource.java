package com.acme.web;

import jakarta.ws.rs.GET;
import jakarta.ws.rs.POST;
import jakarta.ws.rs.Path;
import jakarta.ws.rs.PathParam;

@Path("/orders")
public class OrderResource {
    @GET
    @Path("{ id : \\d+ }")
    public String orderById(@PathParam("id") long id) { return ""; }

    @POST
    public void createOrder(String body) {}

    // a sub-resource locator: its routes depend on the resource it returns
    @Path("{id}/items")
    public OrderLines orderLines(@PathParam("id") long id) { return null; }
}
