# frozen_string_literal: true

require "pg"
require "ledger/account"

module Ledger
  # Totals per owner, read straight from the entries table.
  class Report < Account
    def self.run(owner)
      new(owner).totals
    end

    def totals
      rows = connection.select_all(<<~SQL)
        SELECT owner, SUM(cents) AS total
        FROM entries
        WHERE owner = #{quote(owner)}
        GROUP BY owner
      SQL
      rows.to_a
    end

    def stale(days)
      Entry.find_by_sql("SELECT * FROM entries WHERE created_at < now() - #{days}")
    end

    def purge
      connection.execute("DELETE FROM entries WHERE cents = 0")
    end
  end
end
