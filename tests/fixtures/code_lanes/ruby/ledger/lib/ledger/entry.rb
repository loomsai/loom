# frozen_string_literal: true

module Ledger
  # One posting: an amount in cents.
  class Entry
    attr_reader :cents

    def initialize(cents)
      @cents = cents
    end

    def to_s
      format("%d", cents)
    end
  end
end
