.PHONY: verify sync lint test db-smoke compose-check

verify sync lint test db-smoke compose-check:
	@"$(dir $(lastword $(MAKEFILE_LIST)))scripts/verify.sh" $@
