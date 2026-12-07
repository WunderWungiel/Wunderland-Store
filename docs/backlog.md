# Backlog

Follow-ups carried over from the implementation plans.

## Native clients

- Try installing SIS, SISX and JAD/JAR downloads on real Symbian devices. Check that the installer recognizes the served MIME types and the client decodes Unicode JSON correctly.
- Check how clients handle HTTPS-only external download URLs, and decide how a client should check for its own updates.
- Check published news for relative links that fail in native clients.

## Store management

- Do a manual browser pass for submissions, published content editing and news. Include the contributor pages on Symbian.
- Consider admin screens for categories, platforms, content types, legacy ID mappings and user accounts. Check whether `categories_legacy` is still needed before changing it.
- Revisit admin write endpoints for content and news when a native client needs them. Keep validation and publishing behavior shared with the web admin flows.
- Revisit rating sort precision, a popularity sort and API rate limiting when there is a client need.

## Privacy and moderation

- Decide whether uploads need an explicit acknowledgement of the submission rules.
- Consider self-service account deletion and export. The current privacy request path is email.
- Define log retention and configure rotation in the deployment.
- Consider a taken-down filter and notices for other moderation actions that make published items unavailable.
