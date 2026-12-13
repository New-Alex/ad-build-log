---
name: browser-evidence
description: Use an existing Playwright installation to capture reproducible local browser evidence for one criterion.
---

Use a disposable browser context and the approved local origin. Never install browsers, upload files or reuse authenticated sessions without permission. Read get_card and save its fingerprint. Collect pageerror messages before navigation. Reproduce the steps with accessible role locators, assert the expected text and capture the smallest relevant element. Redact identifiers. Save the PNG and sanitized error list outside the checkout. Recheck the fingerprint.

Example request: “Document C1 on the T-12 certificate.” Open the exported HTML locally. With Playwright locate the heading containing C1, assert it reads confirmed on fix, expand its Evidence and details section, then capture that section. Record the steps, viewport, actual heading, error count and relative artifact name with its SHA-256 in a submit_review message for C1. Use a test reference and a reviewer verdict only if independently checked. Keep the PNG next to the handoff. The message references it, the server does not upload images. If Playwright is unavailable report that limitation.
