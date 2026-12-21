// The words of a source's Explain access: its fields, its answer and the reason codes the
// server answers with.

/** One plain sentence per reason code the server answers, in the order it lists them, none
 *  naming an item. tests/unit/test_library_sources_words.py holds the keys equal to the
 *  server's codes. Keep each entry's key on its own line, at two spaces. */
export const ACCESS_CODE_WORDS: Record<string, string> = {
  item_not_found: "The namespace holds no such item, or it is one you may not explain.",
  namespace_grant: "A grant lets the person read the namespace, or it is their personal namespace.",
  org_admin: "The person holds no grant but is an org admin, who reads this namespace.",
  platform_admin: "The person holds no grant but is a platform admin, who reads this namespace.",
  no_namespace_grant: "Neither a grant nor an admin role lets the person read the namespace.",
  not_a_person: "This is a bot, an agent or a group: an access list admits one only when it admits anyone.",
  identity_ambiguous: "The address belongs to more than one account, so nothing was judged for it.",
  no_verified_email: "The person has no verified email, so no email, domain or group entry can match.",
  copy_withheld: "Reads leave a copy out: its source was not verified recently, or switched to provider permissions.",
  list_unread: "A copy has no current access list, so nobody reads it.",
  list_stale: "A copy's access list, or its source's listing, is older than the source allows.",
  anyone: "A copy's access list admits anyone.",
  listed_owner: "The person owns a copy.",
  listed_email: "A verified email of the person is on a copy's access list.",
  listed_domain: "The person's verified domain is on a copy's access list.",
  listed_group: "The person is in a group on a copy's access list, its members read recently enough.",
  membership_stale: "A group on a copy's access list holds the person, but its members were read too long ago.",
  not_listed: "No entry of a copy's access list names the person, or the copy is kept for its owner alone.",
  not_discoverable: "A copy's access list admits the person, but search and listing leave it out for them.",
};

export const UNKNOWN_CODE = "This dashboard has no description for this code yet.";

/** The sentence for `code`, or `UNKNOWN_CODE` for one a newer server answers. */
export function accessCodeWords(code: string): string {
  return Object.hasOwn(ACCESS_CODE_WORDS, code) ? ACCESS_CODE_WORDS[code] : UNKNOWN_CODE;
}

export const EXPLAIN_HEADING = "Explain access";
export const EXPLAIN = "Explain";
export const ITEM_LABEL = "Item";
export const ITEM_HINT = "Its address as its source names it";
export const PRINCIPAL_LABEL = "Person";
export const PRINCIPAL_HINT = "An email or a sign-in subject";
export const FILL_BOTH = "Enter an item and a person.";
export const ASKING = "Explaining access";
/** Echoes what was typed, never words of the answer. */
export const RESULT_FOR = (principal: string, item: string) => `For ${principal} on ${item}`;
export const READS = "Can read";
export const DOES_NOT_READ = "Cannot read";
export const REASONS = "Reasons";
export const CODES_ONLY_NOTE = "Explain access answers with reason codes only, never the item's title or text.";
export const NOT_SERVED_LINE = "This server does not explain access yet. Try again after the upgrade.";
