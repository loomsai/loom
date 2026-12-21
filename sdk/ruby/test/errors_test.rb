# frozen_string_literal: true

require_relative "test_helper"

class ErrorsTest < LoomTest
  # status, code, category, retryable: one answer per category the server names.
  CATEGORY_ANSWERS = [
    [422, "VALIDATION_FAILED", "input", false],
    [403, "AUTH_INSUFFICIENT", "auth", false],
    [429, "RATE_LIMITED", "capacity", true],
    [503, "STORE_UNAVAILABLE", "dependency", true],
    [503, "TENANCY_REFUSED", "configuration", false],
    [500, "INTERNAL_ERROR", "internal", false]
  ].freeze

  CATEGORY_ANSWERS.each do |status, code, category, retryable|
    define_method("test_a_#{category}_answer_carries_its_code_category_retryable_and_status") do
      respond_json(status, { detail: { code: code, message: "refused", category: category, retryable: retryable } },
                   { "X-Request-Id" => "req-1" })

      error = assert_raises(Loom::Error) { client.get("k") }

      assert_equal code, error.code
      assert_equal category, error.category
      assert_equal retryable, error.retryable?
      assert_equal status, error.status
      assert_equal "memory.get", error.op
      assert_equal "req-1", error.request_id
      assert_equal "memory.get: HTTP #{status} #{code}: refused", error.message
    end
  end

  def test_the_server_body_wins_over_the_class_of_the_http_status
    respond_json(503, { detail: { code: "TENANCY_REFUSED", message: "m", category: "configuration",
                                  retryable: false } })

    error = assert_raises(Loom::Error) { client.set("k", "v") }

    assert_equal "configuration", error.category
    refute error.retryable?
  end

  def test_a_rate_limit_names_how_long_to_wait_from_the_body_or_the_header
    respond_json(429, { detail: { code: "RATE_LIMITED", message: "slow down", retry_after_s: 2.5 } })
    from_body = assert_raises(Loom::Error) { client.get("k") }

    respond_json(429, { detail: { code: "RATE_LIMITED", message: "slow down" } }, { "Retry-After" => "7" })
    from_header = assert_raises(Loom::Error) { client.get("k") }

    assert_in_delta 2.5, from_body.retry_after
    assert_in_delta 7.0, from_header.retry_after
    assert_equal "capacity", from_header.category
    assert from_header.retryable?
  end

  def test_an_answer_with_no_wait_has_no_retry_after
    respond_json(404, { detail: { code: "RESOURCE_NOT_FOUND", message: "gone" } })

    assert_nil assert_raises(Loom::Error) { client.get("k") }.retry_after
  end

  def test_a_plain_string_detail_becomes_the_message
    respond_json(400, { detail: "bad request" })

    error = assert_raises(Loom::Error) { client.get("k") }

    assert_equal "", error.code
    assert_equal "memory.get: HTTP 400: bad request", error.message
  end

  def test_a_proxy_page_is_classed_by_its_http_status
    @server.respond(502, "<html>Bad Gateway</html>")

    error = assert_raises(Loom::Error) { client.get("k") }

    assert_equal 502, error.status
    assert_equal "dependency", error.category
    assert error.retryable?
    assert_includes error.message, "Bad Gateway"
  end

  def test_a_2xx_answer_that_is_not_json_is_an_invalid_response_that_is_not_retryable
    @server.respond(200, "<html>captive portal</html>")

    error = assert_raises(Loom::Error) { client.get("k") }

    assert_equal Loom::CODE_INVALID_RESPONSE, error.code
    assert_equal "internal", error.category
    refute error.retryable?
    assert_equal 200, error.status
  end

  def test_a_redirect_is_an_error_and_is_not_followed
    @server.respond(302, "", { "Location" => "http://127.0.0.1:1/elsewhere" })

    error = assert_raises(Loom::Error) { client(api_key: "tok").set("k", "secret") }

    assert_equal 302, error.status
    assert_equal 1, @server.requests.size
  end

  REDIRECT_SENTENCE = "the server answered a redirect, which the client does not follow: " \
                      "set base_url to the address it redirects to"

  # What a redirect's answer can hold: a page, an error body that names a code with a
  # class of its own, a category, a retry and a wait, a plain detail, and nothing.
  REDIRECT_BODIES = ["moved to https://other.example/x",
                     JSON.generate({ detail: { code: "PINNED_CONFLICT", message: "word-a", category: "capacity",
                                               retryable: true, retry_after_s: 7, pinned_blocker_id: "key-1" } }),
                     JSON.generate({ code: "RATE_LIMITED", message: "word-a", retryable: true }),
                     JSON.generate({ detail: "word-a" }), ""].freeze

  [301, 302, 303, 307, 308].each do |status|
    define_method("test_a_#{status}_answer_is_named_in_a_fixed_sentence_and_sent_once") do
      REDIRECT_BODIES.each do |body|
        @server.respond(status, body, { "Location" => "https://other.example/x", "X-Request-Id" => "req-1" })
        # memory.set is a write the default policy sends again after a retryable answer.
        loom = client(api_key: "tok", retry_policy: { max_attempts: 3, backoff: 0.0 }, sleeper: ->(_) {})

        error = assert_raises(Loom::Error) { loom.set("k", "word-b") }

        assert_instance_of Loom::Error, error, body
        assert_equal [status, "", "input", false, nil, "req-1", {}],
                     [error.status, error.code, error.category, error.retryable?, error.retry_after,
                      error.request_id, error.detail], body
        assert_equal "memory.set: HTTP #{status}: #{REDIRECT_SENTENCE}", error.message
        %w[word-a moved other.example PINNED_CONFLICT RATE_LIMITED key-1].each do |part|
          refute_includes error.message, part
        end
      end
      assert_equal REDIRECT_BODIES.size, @server.requests.size
    end
  end

  def test_an_answer_that_is_no_redirect_keeps_its_body
    [300, 400].each do |status|
      respond_json(status, { detail: { code: "VALIDATION", message: "word-a" } })

      error = assert_raises(Loom::Error) { client.get("k") }

      assert_equal "memory.get: HTTP #{status} VALIDATION: word-a", error.message
    end
  end

  def test_a_connection_that_never_answers_is_a_network_error_that_is_not_retryable
    error = assert_raises(Loom::Error) do
      Loom::Client.new(base_url: "http://127.0.0.1:1", open_timeout: 2).get("k")
    end

    assert_equal Loom::CODE_NETWORK, error.code
    assert_equal "dependency", error.category
    refute error.retryable?
    assert_equal 0, error.status
  end

  def test_a_tls_server_whose_certificate_cannot_be_verified_is_a_network_error
    server = untrusted_tls_server

    error = assert_raises(Loom::Error) do
      Loom::Client.new(base_url: "https://127.0.0.1:#{server.addr[1]}", open_timeout: 2).get("k")
    end

    assert_equal Loom::CODE_NETWORK, error.code
    assert_equal "dependency", error.category
    refute error.retryable?
    assert_equal 0, error.status
  ensure
    server&.close
  end

  def test_a_server_code_raises_its_own_class_with_the_whole_detail
    respond_json(409, { detail: { code: "PINNED_CONFLICT", message: "pinned", category: "input", retryable: false,
                                  pinned_blocker_id: "m9" } })

    error = assert_raises(Loom::PinnedConflict) { client.memory.set(memory_key: "k", value: "v") }

    assert_kind_of Loom::Error, error
    assert_equal "PINNED_CONFLICT", error.code
    assert_equal "m9", error.detail["pinned_blocker_id"]
  end

  def test_a_rate_limit_raises_rate_limited
    respond_json(429, { detail: { code: "RATE_LIMITED", message: "slow down" } }, { "Retry-After" => "4" })

    error = assert_raises(Loom::RateLimited) { client.get("k") }

    assert_in_delta 4.0, error.retry_after
  end

  def test_an_error_answer_that_does_not_echo_the_request_id_keeps_the_one_sent
    respond_json(422, { detail: { code: "VALIDATION_FAILED", message: "bad" } })

    error = assert_raises(Loom::ValidationFailed) { client.get("k") }

    assert_equal sent.headers["x-request-id"], error.request_id
    refute_empty error.request_id
  end

  def test_a_code_with_no_class_raises_error_itself
    respond_json(418, { detail: { code: "BRAND_NEW_CODE", message: "teapot" } })

    error = assert_raises(Loom::Error) { client.get("k") }

    assert_instance_of Loom::Error, error
    assert_equal "BRAND_NEW_CODE", error.code
  end

  def test_every_generated_error_class_names_its_code
    assert_operator Loom::ERROR_CLASSES.size, :>=, 100
    Loom::ERROR_CLASSES.each do |code, klass|
      assert_equal code, klass::CODE
      assert_operator klass, :<, Loom::Error
    end
  end

  private

  # A TLS listener with a self-signed certificate no client trusts.
  def untrusted_tls_server
    key = OpenSSL::PKey::RSA.new(2048)
    cert = OpenSSL::X509::Certificate.new
    cert.version = 2
    cert.serial = 1
    cert.subject = cert.issuer = OpenSSL::X509::Name.parse("/CN=localhost")
    cert.public_key = key.public_key
    cert.not_before = Time.now - 60
    cert.not_after = Time.now + 3600
    cert.sign(key, OpenSSL::Digest.new("SHA256"))

    context = OpenSSL::SSL::SSLContext.new
    context.cert = cert
    context.key = key
    tcp = TCPServer.new("127.0.0.1", 0)
    server = OpenSSL::SSL::SSLServer.new(tcp, context)
    Thread.new do
      loop { server.accept.close }
    rescue StandardError
      retry unless tcp.closed?
    end
    server
  end
end
