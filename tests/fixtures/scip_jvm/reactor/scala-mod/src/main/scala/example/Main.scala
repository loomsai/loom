package example

object Main {
  def main(args: Array[String]): Unit = {
    val alice = User("Alice", 30)
    val msg = alice.greet("Hello")
    val isAdult = User.adult(alice)
    val users = List(alice, User("Bob", 15))
    val adults = users.filter(User.adult)
    println(s"adults=${adults.size}, msg=$msg, isAdult=$isAdult")
  }
}
