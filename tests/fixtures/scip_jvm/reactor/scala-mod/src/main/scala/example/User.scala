package example

case class User(name: String, age: Int) {
  def greet(greeting: String): String = s"$greeting, $name!"
}

object User {
  def adult(u: User): Boolean = u.age >= 18
}
