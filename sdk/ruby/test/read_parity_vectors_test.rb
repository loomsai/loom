# frozen_string_literal: true

require_relative "test_helper"

# The shared read parity vectors: one call per read op of the server's surface census.
# The client sends each vector's request as given and returns the answer unchanged, or raises
# the refusal's code and status. The other SDKs and the live parity test read the same files;
# tests/read_parity.py states the comparison every one of them makes.
class ReadParityVectorsTest < LoomTest
  VECTORS = Dir[File.expand_path("../../testdata/read_parity/*.json", __dir__)].sort.map do |path|
    JSON.parse(File.read(path, encoding: "UTF-8"))
  end
  IDENTITY = { org: "acme", namespace: "team", agent: "parity" }.freeze
  # What a client adds to a call that does not carry it: the identity it was built with, and
  # "-", the placeholder the server reads as no user, session or run.
  STAMPS = IDENTITY.transform_keys(&:to_s).merge("user_id" => "-", "session_id" => "-", "run_id" => "-").freeze

  def test_the_vectors_are_read
    refute_empty VECTORS
  end

  VECTORS.each do |vector|
    define_method("test_#{vector.fetch("op").tr(".", "_")}") { check(vector) }
  end

  private

  def check(vector)
    op = vector.fetch("op")
    request = vector.fetch("request")
    refusal = vector["refusal"]
    if refusal
      respond_json(refusal.fetch("status"), { detail: { code: refusal.fetch("code"), message: refusal.fetch("why") } })
      error = assert_raises(Loom::Error) { client(**IDENTITY).call(op, request) }
      assert_equal [refusal.fetch("code"), refusal.fetch("status")], [error.code, error.status]
    else
      respond_json(200, vector.fetch("answer"))
      dropped = vector.fetch("volatile").map { |path| pointer(path) }
      assert_equal normalized(vector.fetch("answer"), dropped), normalized(client(**IDENTITY).call(op, request), dropped)
    end
    assert_equal ["/v1/#{op}"], @server.requests.map(&:path)
    assert_equal normalized(request), normalized(unstamped(sent_body, request))
  end

  # The reference tokens of an RFC 6901 JSON pointer.
  def pointer(path)
    path.delete_prefix("/").split("/").map { |t| t.gsub("~1", "/").gsub("~0", "~") }
  end

  # +value+ without the members +dropped+ names (each one a +pointer+'s tokens) and without
  # every object key whose value is null.
  def normalized(value, dropped = [], at = [])
    case value
    when Hash
      value.each_with_object({}) do |(key, item), kept|
        next if item.nil? || dropped.include?([*at, key])

        kept[key] = normalized(item, dropped, [*at, key])
      end
    when Array then value.each_with_index.map { |item, i| normalized(item, dropped, [*at, i.to_s]) }
    else value
    end
  end

  # +received+ without the keys its client stamped: a key of STAMPS the request does not
  # carry, holding the stamp's value.
  def unstamped(received, request)
    received.reject { |key, value| !request.key?(key) && STAMPS.key?(key) && STAMPS[key] == value }
  end
end
