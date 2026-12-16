package example;

import java.util.List;
import java.util.stream.Collectors;

public class Greeter {

    private final String prefix;

    public Greeter(String prefix) {
        this.prefix = prefix;
    }

    public String greet(String name) {
        return prefix + ", " + name + "!";
    }

    public List<String> greetAll(List<String> names) {
        return names.stream().map(this::greet).collect(Collectors.toList());
    }
}
