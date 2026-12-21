# frozen_string_literal: true

require "uri"

module ClickHouse
  module Loom
    # Logging with one redaction point, the same lines and rules as the TypeScript
    # (logging.ts) and Python (_logging.py) SDKs. Two rows differ by design: a binary
    # String is text here, where those two show a value of bytes as "…" alone, and the
    # last four characters of a secret are shown only when they are ASCII.
    #
    # Logging is opt-in: a client logs only when it is given a logger (Client.new(logger:)
    # or ClickHouse::Loom.configure), any object with debug, info, warn and error, such as
    # a ::Logger or Rails.logger. It then writes one line per completed call at info
    # ("memory.get 200 12 ms attempts=1 rid=..."), each retry and 429 wait at warn, the
    # final failure at error, and the request with its headers at debug. Lines below the
    # level (log_level:, else LOOM_LOG_LEVEL, else warn) are dropped before they reach the
    # logger.
    #
    # Credentials never reach the logger: header values go through redact_headers, where a
    # header is a credential by the end of its name (CREDENTIAL_SUFFIXES) or when its name
    # is not an HTTP token (HEADER_NAME), and every line goes through redact_text, so a
    # bearer token that ends up in a message by mistake still shows only its last four
    # characters, and a URL loses its user information (user:password@). A text that
    # names the server names it through server_shown: without user information, query or
    # fragment.
    module Logging
      LEVELS = %i[debug info warn error off].freeze
      DEFAULT_LEVEL = :warn

      RANK = { debug: 0, info: 1, warn: 2, error: 3, off: 4 }.freeze

      # LOOM_LOG_LEVEL is shared with the server and the Python SDK, which take Python's
      # level names.
      STDLIB_ALIASES = { "warning" => :warn, "critical" => :error, "fatal" => :error, "notset" => :debug }.freeze

      # A credential header is one whose name, in lower case, ends in one of these words
      # ("X-Api-Key", "Proxy-Authorization", "X-Auth-Token", "apikey"), or whose name is
      # not an HTTP token (HEADER_NAME): at most the last four characters of the last word
      # of its value survive, and for a name that ends in "authorization" a scheme word of
      # SCHEMES ("Bearer"). A cookie or an API key has no scheme, so its first word is part
      # of the secret. A name is read as given: its ends are not stripped, so a name with a
      # space at an end is not a token.
      CREDENTIAL_SUFFIXES = %w[authorization cookie key secret token].freeze

      # A header name: one or more HTTP token characters.
      HEADER_NAME = /\A[!\#\$%&'*+\-.^_`|~0-9A-Za-z]+\z/

      # The one name that ends in such a word and is shown: a replay label, read to tell
      # which send a retry repeats.
      NOT_A_CREDENTIAL = "idempotency-key"

      # The scheme words a line keeps, in lower case, in a header and in free text. Any
      # other first word of a header is part of the secret.
      SCHEMES = %w[bearer basic token].freeze

      # The user information in a URL: "https://user:secret@host" keeps "https://host".
      URL_USERINFO = %r{\b([a-z][a-z0-9+.-]*://)[^\s/?#@]+@}i

      BEARER = %r{\b(#{SCHEMES.join("|")})\s+([A-Za-z0-9._~+/=-]{8,})}i

      # What a text holds in place of a server address that cannot be shown. No client
      # takes it as an address.
      SERVER_PLACEHOLDER = "<server-url>"

      module_function

      # A level from a String or Symbol, naming +source+ when it is not one. The value
      # itself is never repeated: a credential set there by mistake would reach the log.
      def parse_level(value, source)
        key = value.to_s.strip.downcase
        return key.to_sym if LEVELS.include?(key.to_sym)
        return STDLIB_ALIASES[key] if STDLIB_ALIASES.key?(key)

        raise ArgumentError, "#{source}: invalid log level; expected one of #{LEVELS.join(", ")}"
      end

      # A secret as a log line may show it: "…" and, past 8 characters, its last four
      # when they are ASCII: a binary string joins the line's text only where it is.
      def redact_secret(secret)
        secret = secret.to_s.strip
        tail = secret[-4..] if secret.length > 8
        tail&.ascii_only? ? "…#{tail}" : "…"
      end

      # +secret+ behind its scheme word. A Basic credential decodes to a user name and a
      # password, so no character of it is shown.
      def after_scheme(scheme, secret)
        scheme.downcase == "basic" ? "#{scheme} …" : "#{scheme} #{redact_secret(secret)}"
      end
      private_class_method :after_scheme

      # The value of header +name+ as it may appear in a log line. A name that is neither
      # a String nor a Symbol is a credential header, as is one that is not an HTTP token:
      # what cannot be read as a header name is not shown. A credential that is not a
      # String is never converted: no character of it is shown.
      def redact_header_value(name, value)
        return "…" unless name.is_a?(String) || name.is_a?(Symbol)

        name = name.to_s
        lower = name.downcase
        shown = lower == NOT_A_CREDENTIAL || !lower.end_with?(*CREDENTIAL_SUFFIXES)
        return value if shown && name.match?(HEADER_NAME)
        return "…" unless value.is_a?(String)

        # The eight characters are counted on the last word, so a short one shows no character.
        words = value.split
        scheme = words.first if words.size > 1 && lower.end_with?("authorization")
        # A Basic credential decodes to a user name and a password: it shows no character
        # under any credential header, and its scheme word only where a name keeps one.
        return "…" if words.size > 1 && words.first.downcase == "basic" && !scheme
        return redact_secret(words.last) unless scheme && SCHEMES.include?(scheme.downcase)

        after_scheme(scheme, words.last)
      end

      # A copy of +headers+ safe for a log line. The one redaction point.
      def redact_headers(headers)
        headers.to_h { |name, value| [name, redact_header_value(name, value)] }
      end

      # Rewrites bearer / basic / token credentials embedded in free text, and drops the
      # user information from any URL in it.
      def redact_text(text)
        text.to_s
            .gsub(BEARER) { after_scheme(Regexp.last_match(1), Regexp.last_match(2)) }
            .gsub(URL_USERINFO, '\1')
      end

      # A server address as a text names it: without user:password@, query or fragment,
      # its host, port and path as given. An address that holds none of "@", "?" and "#",
      # and no "%40" in its host part, is repeated as given. SERVER_PLACEHOLDER for an
      # address that still holds "@" once its user information is cut, where what stands
      # before the "@" cannot be told from a path, for a value that is no http(s) URL
      # with a host and holds one of the three, and for an address whose host part holds
      # "%40" once its user information, query and fragment are cut, where it would read
      # as an "@".
      def server_shown(text)
        text = text.to_s
        return without_at_in_host_part(text) unless text.match?(/[@?#]/)

        uri = URI(text)
        return SERVER_PLACEHOLDER unless uri.is_a?(URI::HTTP) && !uri.host.to_s.empty?

        # The user information is the authority up to its last "@", whatever the case of the scheme.
        shown = text.sub(%r{\A([a-z][a-z0-9+.-]*://)[^/?#]*@}i, '\1')
        shown.include?("@") ? SERVER_PLACEHOLDER : without_at_in_host_part(shown[/\A[^?#]*/])
      rescue URI::InvalidURIError
        SERVER_PLACEHOLDER
      end

      # +shown+, or SERVER_PLACEHOLDER when its host part holds "%40": the text between
      # its first "//" and the first "/", "?" or "#" after it.
      def without_at_in_host_part(shown)
        shown.partition("//").last[%r{\A[^/?#]*}].include?("%40") ? SERVER_PLACEHOLDER : shown
      end
      private_class_method :without_at_in_host_part

      # The logger a client writes to: +sink+ filtered to +level+ and above, every line
      # redacted. A nil +sink+ (no logger configured) or level :off logs nothing.
      # +level+ nil reads LOOM_LOG_LEVEL; a value there it cannot read is a warning on
      # +sink+, not a failed client, and the default level applies.
      def logger_for(sink, level, env: ENV)
        return NULL if sink.nil?

        level = level.nil? ? level_from_env(sink, env) : parse_level(level, "log_level")
        level == :off ? NULL : Leveled.new(sink, level)
      end

      def level_from_env(sink, env)
        raw = env.fetch("LOOM_LOG_LEVEL", "").to_s.strip
        return DEFAULT_LEVEL if raw.empty?

        parse_level(raw, "LOOM_LOG_LEVEL")
      rescue ArgumentError => e
        sink.warn(redact_text("#{e.message}; using #{DEFAULT_LEVEL}"))
        DEFAULT_LEVEL
      end

      # +sink+ filtered to +level+ and above, with every line redacted.
      class Leveled
        attr_reader :level

        def initialize(sink, level)
          @sink = sink
          @level = level
        end

        # Whether a debug line is written: a client builds one, with its copy of the
        # headers, only then.
        def debug? = RANK[:debug] >= RANK[@level]

        %i[debug info warn error].each do |at|
          define_method(at) do |message|
            @sink.public_send(at, Logging.redact_text(message)) if RANK[at] >= RANK[@level]
            nil
          end
        end
      end

      # Logs nothing.
      class Null
        def debug? = false
        def debug(_message) = nil
        def info(_message) = nil
        def warn(_message) = nil
        def error(_message) = nil
      end

      NULL = Null.new
    end
  end
end
