# frozen_string_literal: true

require_relative "ledger/version"
require "ledger/account"
require "ledger/report"
require "json"

# Accounts and the entries posted to them.
module Ledger
  class Error < StandardError; end

  def self.open(owner)
    Account.open(owner)
  end

  class << self
    def configure
      yield config
    end

    def config
      @config ||= {}
    end
  end
end
