# frozen_string_literal: true

module Ledger
  # Records what happened to an object.
  module Auditable
    def audit(event)
      log.push(event)
    end

    def log
      @log ||= []
    end
  end
end
