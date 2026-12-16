# frozen_string_literal: true

require_relative "test_helper"

class LoggingTest < LoomTest
  KEY = "lk_live_0123456789abcd1234"

  # Records each line with its level, as a ::Logger would receive it.
  class Capture
    attr_reader :lines

    def initialize
      @lines = []
    end

    %i[debug info warn error].each do |level|
      define_method(level) { |message| @lines << [level, message] }
    end

    def at(level)
      @lines.select { |l, _| l == level }.map(&:last)
    end
  end

  def setup
    super
    @saved_level = ENV.fetch("LOOM_LOG_LEVEL", nil)
    ENV.delete("LOOM_LOG_LEVEL")
    @log = Capture.new
  end

  def teardown
    @saved_level ? ENV["LOOM_LOG_LEVEL"] = @saved_level : ENV.delete("LOOM_LOG_LEVEL")
    super
  end

  # A 503 then a 200 for the first call, a 404 for the second: the same script as the
  # TypeScript SDK's logging test.
  def run_script(level)
    respond_json(503, { detail: { code: "OVERLOADED", message: "busy", category: "capacity", retryable: true } })
    respond_json(200, { found: false }, { "X-Request-Id" => "rid-7" })
    respond_json(404, { detail: { code: "RESOURCE_NOT_FOUND", message: "no" } })
    loom = client(api_key: KEY, logger: @log, log_level: level, retry_policy: { max_attempts: 3, backoff_jitter: 0 },
                  sleeper: ->(_) {})
    loom.memory.get(memory_key: "k")
    assert_raises(Loom::Error) { loom.memory.get(memory_key: "k") }
    @log.lines
  end

  def test_the_raw_api_key_is_never_logged_at_any_level
    %i[debug info warn error].each do |level|
      @log = Capture.new
      lines = run_script(level)

      refute_empty lines, level
      lines.each { |_, text| refute_includes text, KEY, level }
    end
  end

  def test_one_line_per_call_at_info_retries_at_warn_the_failure_at_error_headers_redacted_at_debug
    run_script(:debug)

    info = @log.at(:info)
    assert_equal 1, info.size
    assert_match(/\Amemory\.get 200 \d+ ms attempts=2 rid=rid-7\z/, info.first)
    assert_match(%r{\Amemory\.get attempt 1/3 503 OVERLOADED; retrying in 250 ms \(rid=}, @log.at(:warn).first)
    assert_match(/\Amemory\.get failed after \d+ ms: ResourceNotFound RESOURCE_NOT_FOUND \(404\) \(rid=/,
                 @log.at(:error).first)
    debug = @log.at(:debug).first
    assert_includes debug, "Bearer …1234"
    assert_match(%r{memory\.get → POST http://127\.0\.0\.1:\d+/v1/memory\.get attempt 1 waits 60000 ms bytes \d+},
                 debug)
  end

  def test_the_level_drops_the_lines_below_it
    run_script(:error)

    assert_equal [:error], @log.lines.map(&:first).uniq
  end

  def test_no_logger_logs_nothing_and_the_default_level_is_warn
    respond_json(200, {})
    client.memory.get(memory_key: "k") # no logger: nothing to write to
    respond_json(200, {})
    client(logger: @log).memory.get(memory_key: "k")

    assert_empty @log.lines # info is below the default warn
  end

  def test_log_level_off_logs_nothing
    respond_json(404, { detail: { code: "RESOURCE_NOT_FOUND", message: "no" } })

    assert_raises(Loom::Error) { client(logger: @log, log_level: :off).memory.get(memory_key: "k") }
    assert_empty @log.lines
  end

  def test_loom_log_level_sets_the_level_and_takes_python_names
    ENV["LOOM_LOG_LEVEL"] = "INFO"
    respond_json(200, {})
    client(logger: @log).memory.get(memory_key: "k")

    assert_equal 1, @log.at(:info).size
    assert_equal :error, Loom::Logging.parse_level("CRITICAL", "LOOM_LOG_LEVEL")
    assert_equal :warn, Loom::Logging.parse_level(" warning ", "LOOM_LOG_LEVEL")
  end

  def test_an_unreadable_loom_log_level_warns_and_keeps_the_default
    ENV["LOOM_LOG_LEVEL"] = "loud"

    client(logger: @log)

    assert_equal ["LOOM_LOG_LEVEL: invalid log level; expected one of debug, info, warn, error, off; using warn"],
                 @log.at(:warn)
  end

  def test_an_unreadable_log_level_argument_raises
    error = assert_raises(ArgumentError) { client(logger: @log, log_level: "loud") }
    assert_equal "log_level: invalid log level; expected one of debug, info, warn, error, off", error.message
  end

  def test_the_configured_logger_and_level_are_used
    Loom.configure do |c|
      c.logger = @log
      c.log_level = :info
    end
    respond_json(200, {})
    client.memory.get(memory_key: "k")

    assert_equal 1, @log.at(:info).size
  end

  def test_a_429_wait_is_logged_at_warn
    respond_json(429, { detail: { code: "RATE_LIMITED", message: "slow down" } }, { "Retry-After" => "2" })
    respond_json(200, {})
    client(logger: @log, rate_limit_max_wait: 15, sleeper: ->(_) {}).memory.get(memory_key: "k")

    assert_match(/\Amemory\.get 429 rate limited; waiting 2000 ms \(rid=/, @log.at(:warn).first)
  end

  def test_redact_headers_keeps_the_scheme_and_the_last_four_characters
    assert_equal({ "Authorization" => "Bearer …1234", "Accept" => "application/json", "X-Api-Key" => "…1234",
                   "Cookie" => "…" },
                 Loom::Logging.redact_headers("Authorization" => "Bearer #{KEY}", "Accept" => "application/json",
                                              "X-Api-Key" => KEY, "Cookie" => "short"))
  end

  # A cookie has no scheme: its first word is the session secret itself.
  def test_a_cookie_or_api_key_header_keeps_no_word_of_its_value
    redacted = Loom::Logging.redact_headers(
      "Cookie" => "session=session_secret_0123456789; theme=dark",
      "Set-Cookie" => "session=session_secret_0123456789; Path=/; HttpOnly",
      "X-Api-Key" => "Bearer #{KEY}",
    )

    assert_equal({ "Cookie" => "…dark", "Set-Cookie" => "…", "X-Api-Key" => "…1234" },
                 redacted)
    redacted.each_value { |v| refute_includes v, "session_secret" }
  end

  # A header, its value and the text a log line shows for it. The TypeScript and Python
  # clients' suites hold the same rows (sdk/typescript/src/logging.test.ts,
  # tests/unit/test_sdk_retry_logging.py).
  HEADER_ROWS = [
    ["Authorization", "Bearer made-up-token-0001", "Bearer …0001"],
    ["Authorization", "Basic bWFkZTp1cC1wYXNzd29yZA==", "Basic …"],
    ["Proxy-Authorization", "Basic bWFkZTp1cC1wYXNzd29yZA==", "Basic …"],
    ["Proxy-Authorization", "basic bWFkZTp1cC1wYXNzd29yZA==", "basic …"],
    ["AUTHORIZATION", "Bearer made-up-token-0001", "Bearer …0001"],
    ["Authorization", "bearer made-up-token-0001", "bearer …0001"],
    ["Authorization", "Token made-up-token-0001", "Token …0001"],
    ["Authorization", "Digest made-up-digest-0001", "…0001"],
    ["Authorization", "Bearer made up token", "Bearer …"],
    ["Authorization", "Bearer made up tok", "Bearer …"],
    ["Authorization", "Bearer\tmade-up-token-0001", "Bearer …0001"],
    ["Authorization", "Bearer  made-up-token-0001", "Bearer …0001"],
    ["Authorization", "Bearer made-up\ntoken-0001", "Bearer …0001"],
    ["Authorization", "made-up-token-0001", "…0001"],
    ["Authorization", "Bearer", "…"],
    ["Proxy-Authorization", "made-up-token-0001", "…0001"],
    ["Proxy-Authorization", "made-up-secret-0001 x", "…"],
    ["Proxy-Authorization", "made-up-first made-up-second made-up-third", "…hird"],
    ["X-Api-Key", "made-up-key-0001", "…0001"],
    ["X-Api-Key ", "made-up-key-0001", "…0001"],
    ["X-Api-Key", "  made-up-key-0001\n", "…0001"],
    ["X-Api-Key", "12345678 ", "…"],
    ["X-Api-Key", "", "…"],
    ["X-Api-Key", "made-up-first made-up-second", "…cond"],
    ["X-Api-Key", "made-up-first\nmade-up-second", "…cond"],
    ["X-Api-Key", "made-up-first\tmade-up-second", "…cond"],
    ["X-Api-Key", "made-up-first made-up-second made-up-third", "…hird"],
    ["x-api-key", "made-up-first made-up-second", "…cond"],
    ["X-API-KEY", "made-up-first made-up-second", "…cond"],
    ["X-Api-Key", "a b", "…"],
    ["X-Api-Key", "k1 abcd5678", "…"],
    ["Cookie", "sid=made-up-1", "…up-1"],
    ["Cookie", "sid=ab=cd=made-up-0001", "…0001"],
    ["Cookie", "sid=made-up-1; t=made-up-2", "…up-2"],
    ["Cookie", "sid=made-up-1; t=made-up-2; u=made-up-3", "…up-3"],
    ["COOKIE", "sid=made-up-1; t=made-up-2", "…up-2"],
    ["Cookie", "theme=dark; sid=wxyz", "…"],
    ["Cookie", "sid=made-up-1; t=1", "…"],
    ["Set-Cookie", "sid=made-up-1; HttpOnly", "…"],
    ["Set-Cookie", "sid=made-up-1; Path=/; HttpOnly", "…"],
    ["X-Loom-On-Behalf-Of", "made-up-subject", "made-up-subject"],
    ["Idempotency-Key", "made-up-idem-0001", "made-up-idem-0001"],
  ].freeze

  HEADER_ROWS.each_with_index do |(name, value, shown), row|
    define_method(format("test_a_log_line_shows_the_header_of_row_%02d_as_the_row_says", row + 1)) do
      assert_equal shown, Loom::Logging.redact_header_value(name, value), "#{name}: #{value.inspect}"
    end
  end

  # Neither a token nor a letters-only secret is repeated, from either source.
  def test_an_unreadable_log_level_is_never_echoed
    ["Bearer #{KEY}", "SyntheticLettersOnlySecret", "loud"].each do |value|
      @log = Capture.new
      ENV["LOOM_LOG_LEVEL"] = value
      client(logger: @log)

      assert_equal ["LOOM_LOG_LEVEL: invalid log level; expected one of debug, info, warn, error, off; using warn"],
                   @log.at(:warn), value
      ENV.delete("LOOM_LOG_LEVEL")
      error = assert_raises(ArgumentError) { client(logger: @log, log_level: value) }
      refute_includes error.message, value
    end
  end

  def test_the_debug_line_drops_the_user_information_from_the_base_url
    respond_json(200, {})
    url = @server.base_url.sub("://", "://loom-user:mock_password_0123456789@")
    client(base_url: url, logger: @log, log_level: :debug).memory.get(memory_key: "k")

    debug = @log.at(:debug).first
    assert_match(%r{→ POST http://127\.0\.0\.1:\d+/v1/memory\.get attempt 1}, debug)
    @log.lines.each do |_, text|
      refute_includes text, "mock_password"
      refute_includes text, "loom-user"
    end
  end

  def test_the_debug_line_names_the_server_without_the_query_of_the_base_url
    respond_json(200, {})
    client(base_url: "#{@server.base_url}/?key=word", logger: @log, log_level: :debug).memory.get(memory_key: "k")

    assert_match(%r{\Amemory\.get → POST http://127\.0\.0\.1:\d+//v1/memory\.get attempt 1 }, @log.at(:debug).first)
    @log.lines.each { |_, text| refute_includes text, "key=word" }
    assert_equal "/?key=word/v1/memory.get", sent.path
  end

  SHOWN = "https://loom.example/base"

  def test_server_shown_cuts_the_user_information_the_query_and_the_fragment
    { SHOWN => SHOWN,
      "https://ci:made-up@loom.example/base" => SHOWN,
      "https://made-up@loom.example/base" => SHOWN,
      "https://loom.example/base?key=word" => SHOWN,
      "https://loom.example/base#frag" => SHOWN,
      "https://loom.example/base?" => SHOWN,
      "https://loom.example/base#" => SHOWN,
      "https://ci:made-up@loom.example/base?key=word#frag" => SHOWN,
      "not a url" => "not a url",
      "https://loom.example/%40team" => "https://loom.example/%40team",
      "https://ci:made-up@LOOM.example:443/Base" => "https://LOOM.example:443/Base",
      "HTTPS://ci:made-up@loom.example/base" => "HTTPS://loom.example/base" }.each do |given, shown|
      assert_equal shown, Loom::Logging.server_shown(given), given
      assert_equal shown, Loom::Logging.server_shown(shown), "#{given}, applied twice"
    end
  end

  def test_server_shown_is_the_placeholder_where_it_cannot_tell_an_address
    ["https://loom.example/@team", "https://ci:8443/made-up@loom.example", "https://ci:made-up@loom.example:port",
     "ci:made-up@loom.example", "not a url?x", "https://me@corp:made-up@loom.example/base"].each do |given|
      assert_equal "<server-url>", Loom::Logging.server_shown(given), given
    end
    assert_equal "<server-url>", Loom::Logging.server_shown(Loom::Logging::SERVER_PLACEHOLDER)
  end

  def test_redact_text_drops_url_user_information_anywhere_in_a_line
    assert_equal "cannot reach https://loom.example.com/v1/memory.get",
                 Loom::Logging.redact_text("cannot reach https://u:p4ss@loom.example.com/v1/memory.get")
  end

  # Matching the TypeScript and Python SDKs: the info line times the last attempt, not
  # the backoff before it.
  def test_the_info_line_times_the_last_attempt_not_the_backoff
    respond_json(503, { detail: { code: "OVERLOADED", message: "busy", category: "capacity", retryable: true } })
    respond_json(200, {})
    client(logger: @log, log_level: :info, retry_policy: { max_attempts: 2, backoff_jitter: 0 },
           sleeper: ->(_) { sleep(0.4) }).memory.get(memory_key: "k")

    ms = @log.at(:info).first[/ (\d+) ms /, 1].to_i
    assert_operator ms, :<, 400
  end

  def test_a_token_in_a_message_is_redacted_before_it_reaches_the_logger
    leveled = Loom::Logging.logger_for(@log, :debug)
    leveled.warn("retrying with Authorization: Bearer #{KEY}")

    assert_equal ["retrying with Authorization: Bearer …1234"], @log.at(:warn)
  end

  def test_a_basic_credential_in_a_message_shows_no_character_of_its_value
    leveled = Loom::Logging.logger_for(@log, :debug)
    leveled.warn("retrying with Authorization: Basic bWFkZTp1cC1wYXNzd29yZA==")

    assert_equal ["retrying with Authorization: Basic …"], @log.at(:warn)
  end
end
