package com.acme.web;

import io.micronaut.http.annotation.Controller;
import io.micronaut.http.annotation.Get;

@Controller("/books")
public class BookController {
    @Get("/{isbn}{?fields}")
    public String bookByIsbn(String isbn, String fields) { return ""; }

    @Get
    public String allBooks() { return ""; }
}
