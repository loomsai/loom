# frozen_string_literal: true

require "ledger/auditable"
require "ledger/entry"

module Ledger
  # A balance with its history.
  class Account < ApplicationRecord
    include Auditable
    extend Forwardable

    def self.open(owner)
      account = new(owner)
      account.audit("opened")
      account
    end

    def initialize(owner)
      @owner = owner
      @entries = []
    end

    def deposit(cents)
      post(Entry.new(cents))
    end

    def balance
      @entries.sum(&:cents)
    end

    def close!
      raise "not empty" unless balanced?
      audit("closed")
    end

    private

    def post(entry)
      @entries << entry
      audit("posted")
    end

    def balanced?
      balance.zero?
    end
  end
end
