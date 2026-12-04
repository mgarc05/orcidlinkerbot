Many scholarly articles on Wikidata list their authors only as plain text,
with `author name string (P2093)`, instead of linking to the author's own
item with `author (P50)`. This program finds the cases where the author's
item can be identified with high confidence and writes QuickStatements
commands that make the change. The script queries Crossref and Wikidata to achieve this goal.

A more in-depth overview can be found in [DETAILS.md](DETAILS.md). Created with Claude Opus paired with a lot of human intervention.

## The steps

The work is split into multiple steps. The line under the step boxes shows how much
is waiting for each step.

| Step | What it does |
|---|---|
| **Download ORCID list** | Retrieve every Wikidata item with an ORCID. Those with multiple are ignored.|
| **Find candidates** | Asks Crossref via API or [local yearly dump](https://www.crossref.org/services/metadata-retrieval/public-data-file/) for every work carrying the ORCIDs. Each author + DOI found is a *candidate*, with nothing being set in stone yet. | 
| **Verify candidates** | Finds the Wikidata paper for each DOI, reads the paper and author items (from the Wikidata's QLever), and checks if their names match.. Candidates that pass become *verified matches*.  |
| **Write commands** | Each verified match, after double checking itself and live Wikidata, gets written as a QS command to a file in `output/`. |


## QuickStatements

The `SWITCH_PROPERTY_AND_VALUE` command in QuickStatements 3 [does not work](https://github.com/wikimediabrasil/quickstatements3/issues/475) when a different value type is set. Until this is patched, this script simply adds and removes statements.
