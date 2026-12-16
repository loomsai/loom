# frozen_string_literal: true

require_relative "test_helper"

# Each vector gives the outcome every Loom client gives: the walk over a vector's decoded
# envelope, and a client with a clean store over the bytes of a vector's body. The vectors
# are the file the other clients read.
class SessionProtectionVectorsTest < LoomTest
  VECTORS = File.expand_path("../../testdata/session_protection_vectors.json", __dir__)
  FILE_KEYS = %w[description vectors].freeze
  VECTOR_KEYS = %w[name envelope body expect fill].freeze
  FILL_KEYS = %w[key count value text_repeat].freeze
  REPEAT_KEYS = %w[unit count].freeze
  OUTCOMES = %w[mirrored clean refused].freeze

  # An application's store, in memory, that counts its marks.
  class Store
    attr_reader :state, :marks

    def initialize
      @state = :clean
      @marks = 0
    end

    def read
      @state
    end

    def mark
      @marks += 1
      @state = :protected
    end
  end

  def known!(object, keys, where)
    assert_kind_of Hash, object, where
    assert_empty object.keys - keys, "#{where} holds a key this reader does not know"
  end

  # The vector's envelope with each fill applied in order. Every element of a filled
  # array is a copy of its own, as a decoded answer holds no object twice.
  def envelope_of(vector)
    envelope = JSON.parse(JSON.generate(vector.fetch("envelope")))
    assert_kind_of Hash, envelope, vector["name"]
    Array(vector["fill"]).each do |fill|
      known!(fill, FILL_KEYS, "a fill of #{vector["name"]}")
      assert envelope.key?(fill.fetch("key")), "#{vector["name"]}: fill names a key the envelope lacks"
      repeat = fill["text_repeat"]
      known!(repeat, REPEAT_KEYS, "text_repeat of #{vector["name"]}") unless repeat.nil?
      value = JSON.generate(fill.fetch("value"))
      envelope[fill["key"]] = Array.new(fill.fetch("count")) do
        copy = JSON.parse(value)
        copy["text"] = repeat.fetch("unit") * repeat.fetch("count") unless repeat.nil?
        copy
      end
    end
    envelope
  end

  # A refusal carries no cause: the parser's error for a text block quotes the block.
  # The walk runs with warnings off: the standard library's parser warns each time it
  # reads a number past the double range, which one vector holds.
  def outcome_of(envelope)
    verbose = $VERBOSE
    $VERBOSE = nil
    ClickHouse::Loom::SessionProtection.marked?(envelope) ? "mirrored" : "clean"
  rescue ClickHouse::Loom::SessionProtectionUnavailable => e
    e.cause.nil? ? "refused" : "refused with a cause"
  ensure
    $VERBOSE = verbose
  end

  # The bytes of the vector's answer: a string is its UTF-8 bytes, an integer from 0 to
  # 255 is one byte, and an object is its unit's UTF-8 bytes count times.
  def body_of(vector)
    parts = vector.fetch("body")
    assert_kind_of Array, parts, vector["name"]
    refute_empty parts, vector["name"]
    parts.each_with_object(String.new) do |part, bytes|
      case part
      when String then bytes << part.b
      when Integer
        assert_includes 0..255, part, "#{vector["name"]}: a part of the body that is not one byte"
        bytes << part.chr
      else
        assert_kind_of Hash, part, "#{vector["name"]}: a part of the body"
        assert_equal REPEAT_KEYS.sort, part.keys.sort, "#{vector["name"]}: a part of the body"
        unit, count = part.values_at("unit", "count")
        assert_kind_of String, unit, vector["name"]
        refute_empty unit, vector["name"]
        assert_kind_of Integer, count, vector["name"]
        assert_predicate count, :positive?, vector["name"]
        bytes << (unit.b * count)
      end
    end
  end

  # The outcome of one call that is answered the bytes, on a client with a clean store.
  def body_outcome_of(bytes)
    store = Store.new
    @server.respond(200, bytes, { "Content-Type" => "application/json" })
    error = begin
      client(session_protection: store).memory.get(memory_key: "k")
      nil
    rescue StandardError => e
      e
    end
    marked = store.marks == 1 && store.state == :protected
    return "clean" if error.nil? && store.marks.zero? && store.state == :clean
    return "mirrored" if error.nil? && marked
    return "refused" if error.instance_of?(ClickHouse::Loom::SessionProtectionUnavailable) && error.cause.nil? && marked

    "#{error.class.name} with #{store.marks} marks and the store #{store.state}"
  end

  # A vector holds an envelope, with its fills, or the parts of a body, never both.
  def outcome_for(vector)
    assert vector.key?("envelope") ^ vector.key?("body"), "#{vector["name"]} holds neither or both of envelope and body"
    return outcome_of(envelope_of(vector)) unless vector.key?("body")

    refute vector.key?("fill"), "#{vector["name"]} holds a fill beside a body"
    body_outcome_of(body_of(vector))
  end

  def test_each_vector_gives_its_outcome
    file = JSON.parse(File.read(VECTORS, encoding: "UTF-8"))
    known!(file, FILE_KEYS, "the vector file")
    vectors = file.fetch("vectors")
    refute_empty vectors, "the vector file holds no vector"
    names = vectors.map do |vector|
      known!(vector, VECTOR_KEYS, "vector #{vector["name"].inspect}")
      vector.fetch("name")
    end
    assert_equal names.uniq, names, "a vector name is repeated"

    differing = vectors.filter_map do |vector|
      assert_includes OUTCOMES, vector.fetch("expect"), vector["name"]
      outcome = outcome_for(vector)
      "#{vector["name"]}: #{outcome}, want #{vector["expect"]}" unless outcome == vector["expect"]
    end

    assert_empty differing
  end
end
