require "ledger"

def close_books(ids)
  ids.each { |id| Ledger::Account.open(id).close! }
end

namespace :ledger do
  desc "Close the books"
  task :close do
    close_books([1, 2])
  end
end
