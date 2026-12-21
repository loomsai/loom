package com.acme

package object billing {
  def toPence(pounds: Long): Long = pounds * 100
}
