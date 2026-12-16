# frozen_string_literal: true

require "logger"
require "stringio"
require_relative "test_helper"

# Each vector gives the outcome every Loom client gives: a name the table marks as sent is
# posted to /v1/<op>, and any other name is refused with the vector's text before a
# request is built. The vectors are the file the other clients read.
class OpNameVectorsTest < LoomTest
  VECTORS = File.expand_path("../../testdata/op_name_vectors.json", __dir__)
  NOT_REPEATED = "the op name given: not an op name a request can carry"

  # A token provider that counts how often it is asked.
  class Provider
    attr_reader :asked

    def initialize
      @asked = 0
    end

    def token(_refused)
      @asked += 1
      "made-up"
    end
  end

  # A token provider that changes the caller's String in place when it is asked.
  class Changing
    def initialize(op, changed)
      @op = op
      @changed = changed
    end

    def token(_refused)
      @op.replace(@changed)
      "made-up"
    end
  end

  # A String whose own tests call it an op name.
  class SaysOpName < String
    def ascii_only? = true
    def match?(*) = true
  end

  # An application's store, in memory, that counts its reads and marks.
  class Store
    attr_reader :reads, :marks

    def initialize
      @reads = 0
      @marks = 0
    end

    def read
      @reads += 1
      :clean
    end

    def mark
      @marks += 1
    end
  end

  # A client on a provider, a store and a logger that show what a call reached.
  def watched
    provider = Provider.new
    store = Store.new
    log = StringIO.new
    loom = client(token_provider: provider, session_protection: store, logger: Logger.new(log), log_level: :debug)
    [loom, provider, store, log]
  end

  # What is wrong with the refusal of +op+, or nil: the error, then what the call reached.
  def wrong_refusal(op, text)
    loom, provider, store, log = watched
    before = @server.requests.length
    error = begin
      loom.call(op, {}, automatic_capture: true)
      return "was sent"
    rescue ArgumentError => e
      e
    rescue StandardError => e
      return @server.requests.length == before ? "raised #{e.class}" : "was requested"
    end
    return "raised #{error.class}" unless error.instance_of?(ArgumentError)
    return "said #{error.message.inspect}" unless error.message == text
    return "has a cause" unless error.cause.nil?
    return "was requested" unless @server.requests.length == before
    return "asked the token provider" unless provider.asked.zero?
    return "read the store" unless store.reads.zero? && store.marks.zero?

    "wrote a log line" unless log.string.empty?
  end

  # What is wrong with the send of +op+, or nil.
  def wrong_send(op)
    respond_json(200, {})
    client.call(op, {})
    "went elsewhere" unless sent.method == "POST" && sent.path == "/v1/#{op}"
  rescue StandardError => e
    "raised #{e.class}"
  end

  def test_the_table_has_the_form_every_reader_expects
    vectors = JSON.parse(File.read(VECTORS)).fetch("vectors")

    assert_equal vectors.length, vectors.map { |vector| vector.fetch("name") }.uniq.length
    vectors.each do |vector|
      assert_kind_of String, vector.fetch("op"), vector["name"]
      assert_equal vector.fetch("sent") ? %w[name op sent] : %w[name op sent text], vector.keys.sort, vector["name"]
    end
    # A table without rows of both outcomes would pass the loop of the next case.
    assert_equal [false, true], vectors.map { |vector| vector["sent"] }.uniq.sort_by(&:to_s)
  end

  def test_call_gives_each_vector_its_outcome
    failures = JSON.parse(File.read(VECTORS)).fetch("vectors").filter_map do |vector|
      wrong = vector.fetch("sent") ? wrong_send(vector.fetch("op")) : wrong_refusal(vector.fetch("op"), vector["text"])
      "#{vector.fetch("name")}: #{wrong}" if wrong
    end

    assert_empty failures
  end

  def test_a_value_that_is_not_a_string_is_refused
    assert_nil wrong_refusal(nil, NOT_REPEATED)
    assert_nil wrong_refusal(:"memory.get", NOT_REPEATED)
  end

  def test_a_string_whose_bytes_are_no_valid_text_is_refused
    assert_nil wrong_refusal("memory.get\xFF", NOT_REPEATED)
    assert_nil wrong_refusal("memory.get\xFF".b, NOT_REPEATED)
  end

  def test_a_string_changed_during_the_call_is_sent_as_it_was_checked
    ["memory get", "memory/get"].each do |changed|
      op = +"memory.get"
      respond_json(200, {})
      client(token_provider: Changing.new(op, changed)).call(op, {})

      assert_equal %w[POST /v1/memory.get], [sent.method, sent.path], changed
      assert_equal changed, op
    end
  end

  def test_a_string_subclass_is_checked_by_its_characters
    assert_nil wrong_refusal(SaysOpName.new("memory get"), "memory get: not an op name a request can carry")
    assert_nil wrong_refusal(SaysOpName.new("memory.get\nmemory.set"), NOT_REPEATED)
    assert_nil wrong_send(SaysOpName.new("memory.get"))
  end

  def test_a_name_of_many_parts_gets_the_outcome_of_the_rule
    name = "a#{".a" * 100_000}"

    assert_nil wrong_send(name)
    assert_nil wrong_refusal("#{name}-", NOT_REPEATED)
  end
end
