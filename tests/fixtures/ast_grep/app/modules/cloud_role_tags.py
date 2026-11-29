# Known-hit fixture (§17.2084): two violations, three clean calls.
async def probe(client, logger, describe_exc):
    try:
        await client.get("http://ollama.test:11434/api/tags")
    except Exception as exc:
        logger.warning("cloud_role_tags: ollama unreachable: %s", exc)                 # HIT: bare exception
        logger.error("probe failed: url=%s err=%s", "ollama.test", exc)               # HIT: bare exception
        logger.warning("cloud_role_tags: ollama unreachable: %s", describe_exc(exc))
        logger.warning("probe failed: err=%r", exc)
        logger.debug("probe detail: %s", exc)
