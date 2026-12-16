package example;

import java.util.Arrays;

public class App {

    public static void main(String[] args) {
        Greeter greeter = new Greeter("Hello");
        String msg = greeter.greet("World");
        System.out.println(msg);
        greeter.greetAll(Arrays.asList("Alice", "Bob"))
              .forEach(System.out::println);
    }
}
