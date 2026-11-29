# Templates of a legacy chatroom

A legacy chatroom is a sandbox of a Hub that runs with Agent App mode off (the
entrypoint sets `PANTHEON_APPS_RUNNER=local`). Its agents call their tools
directly. They have no command gateway, so the `pantheon` command that the
templates in `../templates` rely on is not signed in there.

The files here replace the factory files of the same id in such a sandbox
(`template_io.FileBasedTemplateManager`): project, then global, then these,
then `../templates`. Everything not listed here comes from `../templates`.

- `teams/default.md`: General Team as it was before Agent App (1.4.0), without
  the `package` toolset, which this runtime no longer has.
- `agents/researcher.md`, `agents/scientific_illustrator.md`: the sub-agents
  that team names, as they were, without the `code` toolset.
