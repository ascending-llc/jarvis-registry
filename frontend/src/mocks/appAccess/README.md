# Preview app access locally

From `frontend/`, run `VITE_MOCK_APP_ACCESS=true npm start` and open the [local home page](http://localhost:5173/). Alternatively, set `VITE_MOCK_APP_ACCESS=true` in `frontend/.env.development.local` and run `npm start`. The `Local preview` label at the top of the page means mock data is in use.

- Open **My apps** at the bottom of the [MCP detail page](http://localhost:5173/server-edit?id=aws&isReadOnly=true) or the [edit page](http://localhost:5173/server-edit?id=aws). After you revoke Cursor's access to AWS, go back to the home page and open GitHub: Cursor's approval is still there.
- AWS and GitHub use OAuth. [Time](http://localhost:5173/server-edit?id=time) defaults to No Auth. App approvals don't depend on how a server authenticates, so every existing server shows **My apps**.
- Select **Revoke all app access** in the user menu at the bottom left of the home page. Click **View details** to tell apart clients with the same name. After revoking everything, open the same menu item again to see the empty state.

The preview keeps approval changes in browser memory; refresh the page to reset them. To try a scenario below, add the `mockState` parameter to the page URL and reload.

| Scenario | Interaction |
| --- | --- |
| [Empty list](http://localhost:5173/server-edit?id=aws&mockState=empty) | Open My apps to see the state with no approvals |
| [Endless loading](http://localhost:5173/server-edit?id=aws&mockState=loading) | Open My apps to see the skeleton; remove the parameter and refresh to recover |
| [Load failure](http://localhost:5173/server-edit?id=aws&mockState=error) | The first load fails; click Try again to recover |
| [Single revoke failure](http://localhost:5173/server-edit?id=aws&mockState=revokeError) | The first confirmed revoke fails; click Retry to try again |
| [Revoke all interrupted](http://localhost:5173/?mockState=partial) | Two apps remain after revoking all; Try again retries only the remaining approvals |
| [Interactive tokens only](http://localhost:5173/?mockState=tokens) | Revoking all clears only the resource approvals; the tokens stay valid |

The switch only works in Vite development mode. The shared HTTP client handles requests locally, and actions that aren't mocked return an error. To go back to the real backend, remove the switch or set it to `false`, then restart the dev server. The older consent pages' `VITE_MOCK_CONSENT_API` switch works independently.
