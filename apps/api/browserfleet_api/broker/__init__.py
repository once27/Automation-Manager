"""RabbitMQ transport: the outbox publisher and the delivery consumer (ADR-0006).

PostgreSQL stays authoritative. A message here only says "look at this row": it
carries identifiers, never job input or an upload URL.
"""
