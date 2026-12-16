# frozen_string_literal: true

require "json"

module ClickHouse
  module Loom
    # An answer could not be checked for the mirrored mark, the store did not confirm
    # the protected state, or a call the application sends on its own was made on a
    # client without a store. The answer is withheld. Not an Error: it carries no
    # status, no code and no text of any answer.
    class SessionProtectionUnavailable < StandardError
      def initialize
        super("Session protection state could not be confirmed")
      end
    end

    # A call the application sends on its own was refused because the store reads
    # anything but clean. Nothing was sent. Not an Error.
    class AutomaticCaptureSuppressed < StandardError
      def initialize
        super("Automatic session capture is suppressed")
      end
    end

    # Session protection: the declaration a client sends, the walk that finds the
    # mirrored mark in an answer, and the latch over the application's store.
    #
    # The store is the durable state of one logical conversation, an object with +read+
    # and +mark+. Its contract:
    #
    # - The application owns it and gives one store to every client of the conversation.
    # - +read+ returns :clean or :protected. It raises for a missing, damaged or
    #   unreadable state and never answers :clean for a state it did not find.
    # - +mark+ returns only after the protected state is durably stored.
    # - The state only moves from clean to protected: a store has no reset.
    # - Neither method calls a client that holds the store. The client holds its lock
    #   while it calls the store: a call from inside it that the client checks against
    #   the store first (automatic_capture, see Client#call) raises ThreadError and is
    #   not sent, and every other call is sent.
    module SessionProtection
      # The header a declaring client sends with every request, and its value.
      HEADER = "X-Loom-Session-Protection"
      DECLARATION = "v1"

      # The limits of one answer's walk: the nodes visited and the bytes of text blocks read.
      NODE_LIMIT = 10_000
      TEXT_BYTE_LIMIT = 4 * 1024 * 1024

      # The arrays and objects one answer or text block object may hold inside one another.
      DEPTH_LIMIT = 512

      # A character of a text block that is not padding. Padding is what a text block may
      # carry around the object it holds: Unicode white space, U+001C to U+001F, U+FEFF and
      # NUL, written out as the 31 characters every client's walk drops.
      UNPADDED = /[^\u0000\u0009-\u000d\u001c-\u0020\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]/
      private_constant :UNPADDED

      # One backslash of a JSON text and what it takes with it, tried in this order: a
      # high surrogate escape followed at once by a low one, which is a pair; any other
      # escape of a value from D800 to DFFF, which is half of a pair; any other
      # character, so an escaped backslash does not start an escape.
      LONE_SURROGATE = /\\(?:(u[dD][89abAB]\h\h\\u[dD][c-fC-F]\h\h)|(u[dD][89a-fA-F]\h\h)|.)/m
      # The escape for U+FFFD, as long as the escape it replaces.
      REPLACEMENT = "\\ufffd"
      private_constant :LONE_SURROGATE, :REPLACEMENT

      module_function

      # One answer or text block object as JSON: no more than DEPTH_LIMIT arrays and
      # objects inside one another, and an escape for half of a surrogate pair read as
      # U+FFFD. The escape is rewritten before the parse, so the parser's own reading of
      # one decides nothing. Raises JSON::ParserError for a text that is not JSON.
      def decode_answer(text)
        if text.include?("\\ud") || text.include?("\\uD")
          text = text.gsub(LONE_SURROGATE) { Regexp.last_match(2) ? REPLACEMENT : Regexp.last_match(0) }
        end
        JSON.parse(text, max_nesting: DEPTH_LIMIT)
      end

      # Whether a decoded answer carries "mirrored": true: at the top level, under
      # result, structuredContent or error.data, in a row of items, or in the JSON object
      # a text block of content holds. +envelope+ is the answer as JSON.parse returns it:
      # its keys are Strings, and a mark under a Symbol key is not seen. Raises
      # SessionProtectionUnavailable, and nothing else, for a mark that is not a Boolean,
      # a text block that starts an object after its padding and is not one, and an
      # answer past the limits.
      def marked?(envelope)
        stack = [envelope]
        remaining = NODE_LIMIT
        text_bytes = TEXT_BYTE_LIMIT
        until stack.empty?
          remaining -= 1
          raise SessionProtectionUnavailable.new, cause: nil if remaining.negative?

          item = stack.pop
          next unless item.is_a?(Hash)

          if item.key?("mirrored")
            mirrored = item["mirrored"]
            raise SessionProtectionUnavailable.new, cause: nil unless true.equal?(mirrored) || false.equal?(mirrored)
            return true if mirrored
          end
          %w[result structuredContent].each { |key| stack << item[key] if item[key].is_a?(Hash) }
          failure = item["error"]
          stack << failure["data"] if failure.is_a?(Hash) && failure["data"].is_a?(Hash)
          items = item["items"]
          if items.is_a?(Array)
            raise SessionProtectionUnavailable.new, cause: nil if stack.length + items.length > remaining

            stack.concat(items)
          end
          content = item["content"]
          next unless content.is_a?(Array)
          raise SessionProtectionUnavailable.new, cause: nil if stack.length + content.length > remaining

          remaining -= content.length
          content.each do |block|
            next unless block.is_a?(Hash) && block["type"] == "text" && block["text"].is_a?(String)

            text = block["text"]
            text_bytes -= text.bytesize
            raise SessionProtectionUnavailable.new, cause: nil if text_bytes.negative?

            # The object a block holds runs from its first to its last character that is not padding.
            first = text.index(UNPADDED)
            stack << decode_answer(text[first..text.rindex(UNPADDED)]) if first && text[first] == "{"
          end
        end
        false
      rescue StandardError
        # A text block that is not the JSON it starts, or not valid UTF-8, fails here.
        # The parser's own error quotes the block, so it is not kept as the cause.
        raise SessionProtectionUnavailable.new, cause: nil
      end

      # The latch of one client over its store, held in memory. It only moves to
      # protected. Its lock is held across the store's calls and is not reentrant.
      class Latch
        def initialize(store)
          @store = store
          @mutex = Mutex.new
          @tainted = false
        end

        # Whether a call the application sends on its own is refused. A store that
        # cannot be read, or that reads anything but the Symbol :clean, latches; the
        # store is not read again after that.
        def protected?
          @mutex.synchronize do
            unless @tainted
              begin
                @tainted = !:clean.equal?(@store.read)
              rescue StandardError
                @tainted = true
              end
            end
            @tainted
          end
        end

        # Latches first, so no call the application sends on its own starts while the
        # store is written, then asks the store to confirm. Every marked answer asks
        # again: nothing is remembered as confirmed. Raises SessionProtectionUnavailable,
        # without the store's own error, when the store does not read :protected.
        def mark!
          @mutex.synchronize do
            @tainted = true
            confirmed = begin
              @store.mark
              :protected.equal?(@store.read)
            rescue StandardError
              false
            end
            raise SessionProtectionUnavailable.new, cause: nil unless confirmed
          end
          nil
        end
      end
    end
  end
end
