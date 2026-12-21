# frozen_string_literal: true

module ClickHouse
  module Loom
    # The check Client#call runs on every 2xx answer. A server a release behind serves a
    # call whose field it does not know: it answers without it, names a top-level field in
    # ignored_args, and drops a field of each bulk entry without naming it.
    # Generated::APPLIED_FIELDS names, per op, the fields to check and the answer field
    # only a server that applied each one sends ("": ignored_args alone tells). Every Loom
    # SDK runs the same rule, held to sdk/testdata/not_applied_vectors.json.
    module NotApplied
      # The field a reply echoes with the audience it was read for.
      AUDIENCE = "audience"
      # The request header that names the audience; an op whose row names "audience"
      # counts a non-blank one as an audience sent.
      AUDIENCE_HEADER = "X-Loom-Audience"
      # How a row writes a field of each item of the request's "entries".
      EACH = "entries[]."

      # The fields of +checked+ (a row: field => proof) that +payload+ sent and +answer+
      # shows were not applied, in the row's order, each with its "entries[]." prefix. A
      # field is sent when the payload carries it not nil, "entries[].f" when some entry
      # does, and "audience" also when +audience_header+. It is not applied when
      # ignored_args names it (the bare name of "entries[].f"), or when its proof is
      # absent or nil in the answer.
      def self.missing(checked, payload, answer, audience_header: false)
        ignored = Array(answer["ignored_args"])
        checked.select do |field, proof|
          (carries?(payload, field) || (field == AUDIENCE && audience_header)) &&
            (ignored.include?(bare(field)) || (!proof.empty? && answer[proof].nil?))
        end.keys
      end

      # Raises NotAppliedError when +answer+ shows a field of the op's
      # Generated::APPLIED_FIELDS row that the request sent was not applied. +headers+ are
      # the request's; an op with no row is not checked.
      def self.check!(op, payload, answer, headers:, request_id:, status: 200)
        checked = Generated::APPLIED_FIELDS[op]
        return if checked.nil?

        names = missing(checked, payload, answer, audience_header: audience?(headers))
        return if names.empty?

        raise NotAppliedError.new(op, names.map { |field| bare(field) }, !Generated::OPS.fetch(op).read_only,
                                  status: status, request_id: request_id.to_s)
      end

      # Whether +headers+ carry a non-blank X-Loom-Audience header, named in any case.
      def self.audience?(headers)
        headers.any? { |name, value| name.to_s.casecmp?(AUDIENCE_HEADER) && !value.to_s.strip.empty? }
      end

      # A top-level key is a String (Client#call sends string keys); an entry may hold
      # symbol keys, so both are read.
      def self.carries?(payload, field)
        return !payload[field].nil? unless field.start_with?(EACH)

        name = bare(field)
        Array(payload["entries"]).any? do |entry|
          entry.is_a?(Hash) && !(entry[name].nil? && entry[name.to_sym].nil?)
        end
      end
      private_class_method :carries?

      def self.bare(field)
        field.delete_prefix(EACH)
      end
      private_class_method :bare
    end
  end
end
