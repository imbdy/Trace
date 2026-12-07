# Trace code review

Reviewed the source, tests, and workflows at `30e0cb5`. The earlier review's CORS removal, project confinement, request size cap, numeric environment checks, and model text limits are present in this checkout. This report tracks the remaining findings.

| Priority | Finding | Recommended correction |
| --- | --- | --- |
| High | The release workflow passes JavaScript to Python and omits the renderer build on macOS and Linux. It also installs PyInstaller without the screenshot libraries expected by the bundled backend. | Run the backend build with Node, install the screenshot extras, and compile Electron before packaging on all three platforms. |
| Medium | Open-file resolves relative paths from the backend working directory and relies on the original request's directory. Results can fail to open when Trace inferred the root or the user selected a subfolder. | Store the root used for verification with each report. Resolve file paths from that root and retain the request directory for older reports. |
| Medium | The loopback handler can fail to reply to malformed origin headers and accepts some invalid request bodies as empty objects. | Require a matching origin when supplied and return structured errors for malformed headers, incomplete bodies, and invalid JSON objects. |
| Medium | Save, test, and model discovery validate provider URLs differently. Provider changes can also carry a saved endpoint or key into another connection. | Share endpoint validation, keep the Ollama default separate, and reuse saved credentials only at the same endpoint. |
| Medium | Provider reads allocate whole bodies or stream lines before applying size checks. | Bound response bytes before parsing them and enforce the existing assistant text limit as deltas arrive. |
| Low | Invalid environment settings can produce startup tracebacks. The README has broken punctuation, and CI does not compile Electron on ordinary changes. | Report setting errors through the command line, restore the README characters, and add an Electron build check to CI. |

## Fix verification

The follow-up commit implements all six corrections. Local validation on Windows passed 253 Python tests, 28 subtests, and 26 Electron utility tests. The Electron build passed, both workflow files parsed, and the rebuilt Windows backend returned a clear startup error for an invalid port. Validation used command-line tools with the desktop app closed. Installer packaging on the GitHub release matrix remains unverified.
