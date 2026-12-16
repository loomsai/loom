package loom

import "slices"

// CodeReposOption sets fields on a repository listing request.
type CodeReposOption = Option[CodeReposInput]

// WithRepo filters the listing to an owner/name or repository URL.
func WithRepo(repo string) CodeReposOption {
	return func(input *CodeReposInput) {
		input.Repo = Ptr(repo)
	}
}

// WithRepoCandidates asks Loom to resolve an ordered list of repository candidates.
func WithRepoCandidates(repos ...string) CodeReposOption {
	repos = append([]string{}, repos...)
	return func(input *CodeReposInput) {
		input.Repos = Ptr(slices.Clone(repos))
	}
}

// WithRepoFields selects fields to return for each entry.
func WithRepoFields(fields ...string) CodeReposOption {
	fields = append([]string{}, fields...)
	return func(input *CodeReposInput) { input.Fields = Some(slices.Clone(fields)) }
}
