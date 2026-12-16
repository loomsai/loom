# frozen_string_literal: true

require "socket"

# A local HTTP server that answers each request with the next queued response and
# records what it was sent, so the tests run without a Loom.
class FakeServer
  # +header_names+ holds the lower-case name of every header line, in the order sent, so
  # a test can count a header that +headers+ keeps once.
  Request = Struct.new(:method, :path, :headers, :body, :header_names)

  attr_reader :requests

  def initialize
    @server = TCPServer.new("127.0.0.1", 0)
    @requests = []
    @responses = []
    @thread = Thread.new { serve }
  end

  def base_url
    "http://127.0.0.1:#{@server.addr[1]}"
  end

  # Queues the answer to the next request, written after +delay+ seconds.
  def respond(status, body, headers = {}, delay: 0)
    @responses << [status, body, headers, delay]
  end

  # Queues an answer written to the socket as given: the status line, the head and the
  # body are the caller's bytes, and the connection closes after them.
  def respond_raw(bytes)
    @responses << [:raw, bytes, {}, 0]
  end

  def close
    @server.close
    @thread.join(1)
  end

  private

  def serve
    loop do
      client = @server.accept
      # One thread per connection, so a delayed answer does not hold up the next request.
      Thread.new(client) { |c| handle(c) }
    end
  rescue IOError, Errno::EBADF
    nil
  end

  def handle(client)
    request_line = client.gets
    return if request_line.nil? # a client that connected and gave up

    method, path, = request_line.split
    headers = {}
    names = []
    while (line = client.gets) && line != "\r\n"
      name, value = line.split(":", 2)
      names << name.downcase
      headers[name.downcase] = value.strip
    end
    body = client.read(headers.fetch("content-length", "0").to_i).to_s
    @requests << Request.new(method, path, headers, body, names)
    status, payload, extra, delay = @responses.shift || [500, "no response queued", {}, 0]
    sleep(delay) if delay.positive?
    return client.write(payload) if status == :raw

    head = ["HTTP/1.1 #{status} Status", "Content-Length: #{payload.bytesize}", "Connection: close"]
    extra.each { |name, value| head << "#{name}: #{value}" }
    client.write("#{head.join("\r\n")}\r\n\r\n#{payload}")
  ensure
    client.close
  end
end
