# Legal pages, takedowns and privacy: plan

The store hosts other people's software, takes uploads and keeps accounts, and is run from the EU
(Poland). What binds it is mainly GDPR, the Digital Services Act (notice and action, statements of
reasons, a point of contact, moderation rules in the terms) and the Polish e-services act (published
terms, the provider identified). The US DMCA doesn't apply directly, but its notice format is accepted.

A caveat that shapes the scope: the takedown procedure protects the store as a *host* of what users
upload. Items an admin published from the old Ovi catalogue are the store's own publishing; a takedown
procedure shows good faith and gives rights holders a cheap route, but doesn't make those legal.

## Decisions

- Contact details come from a required `legal` section in `config.yaml` (operator, email, country,
  optional address). The store refuses to start without it.
- A takedown moves the files out of `content_dir` into `takedown_dir` (quarantine), so a successful
  counter-notice or a mistake can be undone with **Restore**. Hiding alone isn't enough: the content
  endpoint serves any file on disk by name.
- The takedown e-mail to the uploader is sent whatever `notify_submitters` says (DSA statement of
  reasons); the admin can untick it per takedown.

## Done

1. `/terms`, `/privacy`, `/copyright` (`templates/legal/`), linked from every footer and in the sitemap;
   a "Report this item" mailto link on item pages; a terms line on the registration form.
2. Takedown and restore on the admin edit page (`editing.take_down()` / `restore()`), with the
   `taken_down_at` / `takedown_reason` columns (migration 006), history rows and the uploader e-mail.

## Next

3. **Upload agreement.** Maybe a tick on the upload form, stored with the submission. It must be one
   uploaders can truthfully give: the store is an archive of software whose rights holders mostly can't
   be asked, so not "I have the right to distribute this", but something like "it contains no malware,
   and as far as I know its rights holder hasn't objected". The terms ask only "upload what you're
   allowed to share" and ban re-uploading anything taken down; they don't name cracks on purpose (a
   rule the store wouldn't enforce), and must never invite them (that would cost the hosting exemption).
4. **Account deletion** on the profile page and as `DELETE /api/v1/me`: delete ratings, sessions, tokens
   and open submissions; keep published items but unlink them (`submissions.user_id` to NULL, which
   the code already handles as "a deleted user"). Until then the privacy policy says to e-mail.
   Also a data export (`GET /api/v1/me/export` or an e-mail on request).
5. **Log retention.** Docker's default json-file logs never rotate, so nginx access logs (IP addresses)
   are kept forever. Set `logging: {driver: local, options: {max-size: ..., max-file: ...}}` in
   `compose.yaml`; then the privacy policy can say that logs are deleted after a while too.
6. **API.** Link the terms and privacy policy from `docs/api.md` and from `GET /api/v1/` (so native
   clients can show them at registration).
7. **Smaller things.** A "taken down" filter on `/admin/content`; a statement of reasons for
   other removals of a user's published item (hiding, file removal), if those are used for moderation;
   a news post when the terms change.

Keep the privacy policy in step with the code. It describes what is stored in plain words, without
technical detail or exact periods ("deleted automatically after a while").
