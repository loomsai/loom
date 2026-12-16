package com.acme.scl

case class Tag(name: String) {
  def label: String = s"#$name"
}
