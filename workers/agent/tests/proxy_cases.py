"""Proxy settings, and who accepts them: the installer's options and the worker.

Whatever the installer accepts the worker must accept, or the service it installs would
stop at once. The installer may be the stricter one.
"""

from __future__ import annotations

# Stands for a password: no message may repeat a setting that holds it.
SECRET = "s3cret-MARKER"

# (value, what the installer makes of it or "" if it refuses it, whether the worker
# takes it)
PROXIES: list[tuple[str, str, bool]] = [
    ("http://proxy.corp.example:3128", "http://proxy.corp.example:3128", True),
    ("http://proxy.corp.example:3128/", "http://proxy.corp.example:3128", True),
    ("HTTP://Proxy-1.Corp.Example:80", "http://Proxy-1.Corp.Example:80", True),
    ("http://proxy:65535", "http://proxy:65535", True),
    ("http://proxy:00080", "http://proxy:80", True),
    ("http://my_proxy:3128", "http://my_proxy:3128", True),
    ("http://10.0.0.5:8080", "http://10.0.0.5:8080", True),
    ("http://10.proxy:8080", "http://10.proxy:8080", True),
    ("http://3proxy:8080", "http://3proxy:8080", True),
    ("http://proxy.0xy:8080", "http://proxy.0xy:8080", True),
    ("http://[fd00::5]:8080", "http://[fd00::5]:8080", True),
    ("http://[FD00:0:0::5]:8080/", "http://[fd00::5]:8080", True),
    ("http://[::ffff:10.0.0.5]:8080", "http://[::ffff:10.0.0.5]:8080", True),
    # A last part that is a number makes the browser read an IPv4 address, and write
    # it in another way than it was given.
    ("http://10.5:8080", "", False),
    ("http://167772165:8080", "", False),
    ("http://0x0a000005:8080", "", False),
    ("http://0X0A000005:8080", "", False),
    ("http://010.0.0.5:8080", "", False),
    ("http://10.0.0.05:8080", "", False),
    ("http://10.0.0.0x5:8080", "", False),
    ("http://10.0.0.5.:8080", "", False),
    ("http://10.5.:8080", "", False),
    ("http://10.0.0.256:8080", "", False),
    ("http://1.2.3.4.5:8080", "", False),
    ("http://proxy.0x10:8080", "", False),
    ("http://proxy.example.7:8080", "", False),
    ("http://0x:8080", "", False),
    # Refused by the installer alone: no address, or no name that can be looked up.
    ("http://[fd00:::5]:8080", "", True),
    # Brackets are for IPv6 only: the worker's own connection refuses these two.
    ("http://[1.2.3.4]:80", "", True),
    ("http://[10]:80", "", True),
    ("http://proxy.corp.example.:3128", "", True),
    ("http://proxy..example:3128", "", True),
    ("http://-proxy:3128", "", True),
    (f"http://{'a' * 64}.example:3128", "", True),
    # Not http://host:port.
    ("", "", True),  # to the worker: none
    ("proxy:3128", "", False),
    ("http://proxy", "", False),
    ("http://proxy:0", "", False),
    ("http://proxy:65536", "", False),
    ("http://proxy:3128/path", "", False),
    ("http://proxy:3128?q", "", False),
    ("http://proxy:3128#f", "", False),
    ("https://proxy:3128", "", False),
    ("socks5://proxy:1080", "", False),
    ("http://[fd00::5%1]:8080", "", False),
    ("http://pro xy:3128", "", False),
    (" http://proxy:3128", "", False),
    ("http://proxy:3128\n", "", False),
    ("http://%ProgramData%:3128", "", False),  # the service wrapper expands these
    ("http://pr\u00f6xy:3128", "", False),
    ("http://proxy:\u0663\u0661\u0662\u0668", "", False),
    (f"http://user:{SECRET}@proxy:3128", "", False),
    (f"http://{SECRET}@proxy:3128", "", False),
    (f"user:{SECRET}@proxy:3128", "", False),
    (f"http://user:{SECRET}", "", False),
]

# The same for the hosts that are reached directly.
BYPASSES: list[tuple[str, str, bool]] = [
    ("a.example", "a.example", True),
    ("a.example,b.example:8443", "a.example,b.example:8443", True),
    (" a.example , .b.example,,a.example,", "a.example,.b.example", True),
    ("intranet,10.1.2.3,10.1.2.4:9000", "intranet,10.1.2.3,10.1.2.4:9000", True),
    ("localhost,a.example", "a.example", True),  # always there
    ("localhost", "", True),
    # The worker's own connection ignores these, which Chromium honours.
    ("10.0.0.0/8", "refused", True),
    ("*.a.example", "refused", True),
    ("*", "refused", True),
    ("http://a.example", "refused", True),
    ("[fd00::7]", "refused", True),
    ("fd00::7", "refused", True),
    # Read differently by the two, or by nobody.
    ("10.5", "refused", True),
    ("010.1.2.3", "refused", True),
    (".10.1.2.3", "refused", True),
    ("a.example:0", "refused", True),
    ("a.example:65536", "refused", True),
    ("a..example", "refused", True),
    ("a.example.", "refused", True),
    ("..a.example", "refused", True),
    ("<-loopback>", "refused", False),
    ("a.example;b.example", "refused", False),
    ("a.example b.example", "refused", False),
    (f"user:{SECRET}@a.example", "refused", False),
    (f"a.example,{SECRET}@b.example", "refused", False),
]
