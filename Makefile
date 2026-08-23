PREFIX ?= /usr/local
BINDIR ?= $(PREFIX)/bin

.PHONY: help test demo lint install uninstall

help:
	@echo "make test       run the test suite (stdlib unittest, no deps)"
	@echo "make demo       simulate a month and print a report"
	@echo "make lint       byte-compile check"
	@echo "make install    install to $(BINDIR) and run setup (needs root)"
	@echo "make uninstall  remove nettally and its systemd units (needs root)"

test:
	@python3 tests/test_nettally.py

demo:
	@python3 scripts/demo.py

lint:
	@python3 -m py_compile nettally scripts/demo.py tests/test_nettally.py
	@echo "ok"

install:
	@install -d $(DESTDIR)$(BINDIR)
	@install -m 0755 nettally $(DESTDIR)$(BINDIR)/nettally
	@echo "installed $(DESTDIR)$(BINDIR)/nettally"
	@if [ -z "$(DESTDIR)" ] && [ "$$(id -u)" = 0 ]; then \
		$(BINDIR)/nettally setup; \
	else \
		echo "now run: sudo nettally setup"; \
	fi

uninstall:
	@-nettally uninstall
	@rm -f $(DESTDIR)$(BINDIR)/nettally
