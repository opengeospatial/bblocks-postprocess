<%!
from html import escape as e
from datetime import datetime, timezone
from urllib.parse import urlparse, urljoin
from os.path import basename, relpath
from pathlib import Path
from ogc.na.util import is_url
import re
import os.path

uid = 0
last_uid = None
def get_uid():
    global uid, last_uid
    uid += 1
    last_uid = f"uid-{globals()['uid']}"
    return last_uid
get_filename = lambda s: basename(urlparse(s).path)
def get_source_url(source, report_fn):
    if source.get('sourceUrl'):
        return source['sourceUrl']
    source_fn = source['filename']
    if is_url(source_fn) or not report_fn:
        return source_fn
    if report_fn:
        return os.path.relpath(source_fn, report_fn.resolve().parent)
    return source.get('url', source_fn)


def get_transform_title(source):
    title = f"Transform {source.get('transformId', '')}"
    if source.get('profileId'):
        title += f" \u2192 profile {source['profileId']}"
    if source.get('exampleIndex') is not None:
        title += f" (example {source['exampleIndex']}"
        if source.get('snippetIndex') is not None:
            title += f", snippet {source['snippetIndex']}"
        title += ")"
    return title

%>
<%def name="render_item(report, item, anchor_id)">
                                        <div class="card mb-2 validation-item ${'require-fail' if item['source']['requireFail'] else ''}" id="${e(anchor_id)}">
                                            <div class="card-body">
                                                <div class="card-title mb-0 anchor-container">
                                                    <button type="button" class="btn btn-sm btn-primary collapsed"
                                                            data-bs-toggle="collapse" data-bs-target="#${get_uid()}"
                                                            aria-expanded="false" aria-controls="${last_uid}"
                                                            style="--bs-btn-padding-y: .25rem; --bs-btn-padding-x: .5rem; --bs-btn-font-size: .75rem;">
                                                        <i class="bi bi-caret-right-fill caret"></i>
                                                        Details
                                                    </button>
                                                    % if item['source']['type'] in ('TRANSFORM', 'TRANSFORM_OUTPUT'):
                                                        <span class="fw-semibold">${e(get_transform_title(item['source']))}</span>
                                                    % elif item['source'].get('filename'):
                                                        <a href="${e(get_source_url(item['source'], report_fn))}" target="_blank">${e(re.sub(r'.*/', '', item['source']['filename']))}</a>
                                                    % endif
                                                    <span class="badge bg-secondary ${e(item['source']['type'].lower())}">${e(item['source']['type'].replace('_', ' ').capitalize())}</span>
                                                    % if item['source']['requireFail']:
                                                        <span class="badge text-bg-info">Requires fail</span>
                                                    % endif
                                                    <a class="anchor" href="#${e(anchor_id)}">¶</a>
                                                    <div class="float-end">
                                                        % if item['result'] and item.get('hasWarnings'):
                                                            <span class="badge text-bg-warning me-2">Passed with warnings</span>
                                                        % elif item['result']:
                                                            <span class="badge text-bg-success me-2">Passed</span>
                                                        % else:
                                                            <span class="badge text-bg-danger me-2">Failed</span>
                                                        % endif
                                                    </div>
                                                </div>
                                                <div class="card-text mt-2 validation-text collapse" id="${last_uid}">
                                                    <div class="validation-text-inner">
                                                        % if report.get('globalErrors'):
                                                            <div class="font-monospace entry-message text-danger">Note: Test failed because there are global validation errors.</div>
                                                        % endif
                                                        % for section in item['sections']:
                                                            % if section.get('entries'):
                                                                    <div class="font-monospace subsection-title mt-2">${e(section['title'])}</div>
                                                                <%
                                                                is_plugin_section = section['name'] == 'PLUGIN'
                                                                current_plugin = [None]
                                                                %>
                                                                % for entry in section.get('entries'):
                                                                    <%
                                                                    plugin = entry.get('plugin') if is_plugin_section else None
                                                                    show_plugin_header = plugin and plugin != current_plugin[0]
                                                                    if show_plugin_header:
                                                                        current_plugin[0] = plugin
                                                                    subsection = entry.get('subsection')
                                                                    %>
                                                                    % if show_plugin_header:
                                                                        <div class="font-monospace subsection-title mt-2 text-secondary">${e(plugin)}</div>
                                                                    % endif
                                                                    % if subsection:
                                                                        <div class="font-monospace subsection-title mt-1 text-muted small">${e(subsection)}</div>
                                                                    % endif
                                                                    <%
                                                                    sev = entry.get('severity')
                                                                    entry_class = ('text-warning-emphasis' if sev == 'warning'
                                                                                   else 'text-danger' if entry['isError']
                                                                                   else 'text-secondary' if sev == 'info' else '')
                                                                    # Advisory results that still count as errors (shacl.allow-warnings: false)
                                                                    advisory_error = sev in ('warning', 'info') and entry['isError']
                                                                    %>
                                                                    <div class="font-monospace entry-message section-${e(section['name'].lower())} ${entry_class}">\
% if advisory_error:
<div class="mb-1"><span class="badge text-bg-${'warning' if sev == 'warning' else 'secondary'}">${sev} (counted as error)</span></div>\
% endif
${e(entry['message'])}</div>
                                                                % endfor
                                                            % endif
                                                        % endfor
                                                    </div>
                                                </div>
                                            </div>
                                        </div>
</%def>
<!doctype html>
<html>
    <head>
        <meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>Building Blocks validation report</title>
        <link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/bootstrap-icons@1.11.1/font/bootstrap-icons.css">
        <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.2/dist/css/bootstrap.min.css" rel="stylesheet" integrity="sha384-T3c6CoIi6uLrA9TneNEoa7RxnatzjcDSCmG1MXxSR1GAsXEV/Dwwykc2MPK8M2HN" crossorigin="anonymous">
        <style>
            .entry-message.text-warning-emphasis,
            .entry-message.text-danger {
                border-left: 3px solid var(--bs-warning);
                padding-left: .4rem;
            }
            .entry-message.text-danger {
                border-left-color: var(--bs-danger);
            }
            .entry-message {
                white-space: pre-wrap;
                font-size: 80%;
                line-height: 1.1;
            }
            *[data-bs-toggle] .caret {
                display: inline-block;
                transform: rotate(90deg);
                transition: transform 0.25s;
            }
            *[data-bs-toggle].collapsed .caret {
                transform: rotate(0deg);
            }
            .highlighted {
                animation: highlight-border 3500ms ease-out;
            }
            .highlighted h2 button {
                animation: highlight 3500ms ease-out;
            }
            @keyframes highlight {
                0% {
                    background: #ffff90;
                }
                100% {
                    background: var(--bs-accordion-active-bg);
                }
            }
            @keyframes highlight-border {
                0% {
                    border-color: red;
                    border-width: 2px;
                }
                100% {
                    border-color: var(--bs-accordion-border-color);
                    border-width: var(--bs-accordion-border-width);
                }
            }
            .anchor {
                color: black;
                opacity: 0;
                text-decoration: none;
                margin-left: 0.5em;
                margin-right: 0.5em;
            }
            .anchor-container:hover .anchor {
                opacity: 60%;
            }
            .anchor-container:hover .anchor:hover {
                opacity: 100%;
            }
        </style>
    </head>
    <body>
        <div class="container">
            <h1 class="title">Building blocks validation report</h1>
            <small class="datetime">Generated at ${e(datetime.now(timezone.utc).astimezone().isoformat())}</small>
            % if counts['total'] > 0:
                <p class="summary fw-semibold ${'text-success' if counts['passed'] == counts['total'] else 'text-danger'}">
                    Number of passing building blocks: ${counts['passed']} / ${counts['total']} (${f"{counts['passed'] * 100 / counts['total']:.2f}".rstrip('0').rstrip('.')}%)
                </p>
            % endif
            <div class="text-end small" id="expand-collapse">
                <a href="#" class="expand-all">Expand all</a>
                <a href="#" class="collapse-all">Collapse all</a>
            </div>
            % if reports:
                <div class="accordion mt-2" id="bblock-reports">
                    % for report in reports:
                        <div class="accordion-item bblock-report" data-bblock-id="${e(report['bblockId'])}" id="bblock-${e(report['bblockId'])}">
                            <h2 class="accordion-header bblock-title anchor-container">
                                <button class="accordion-button ${'collapsed' if report['result'] else ''}" type="button"
                                    data-bs-toggle="collapse"
                                    data-bs-target="#bblock-collapse-${e(report['bblockId'].replace('.', '\\.'))}">
                                    <div class="flex-fill">
                                        ${e(report['bblockName'])}
                                        <small class="ms-2 bblock-id">${e(report['bblockId'])}</small>
                                        <a class="anchor" href="#bblock-${e(report['bblockId'])}">¶</a>
                                    </div>

                                    <span class="badge text-bg-${'warning' if report['result'] and report.get('hasWarnings') else 'success' if report['result'] else 'danger'} me-2">
                                        % if report['result'] and report.get('hasWarnings'):
                                            Passed with warnings
                                        % elif report['result']:
                                            Passed
                                        % else:
                                            Tests Failed
                                        % endif
                                        % if report['counts']['total'] > 0:
                                            (${f"{report['counts']['passed'] * 100 / report['counts']['total']:.2f}".rstrip('0').rstrip('.')}% passed)
                                        % else:
                                            (no tests)
                                        % endif
                                    </span>
                                </button>
                            </h2>
                            <div class="accordion-collapse collapse ${'show' if not report['result'] else ''}" id="bblock-collapse-${e(report['bblockId'])}">
                                <div class="accordion-body">
                                    % if report['counts']['total'] > 0:
                                        <p class="summary fw-semibold ${'text-success' if report['counts']['passed'] == report['counts']['total'] else 'text-danger'}">
                                            Test passed: ${report['counts']['passed']} / ${report['counts']['total']}
                                        </p>
                                    % endif
                                    % if report.get('globalErrors'):
                                        <div class="card mb-2 global-validation-item validation-item">
                                            <div class="card-body">
                                                <div class="card-title">
                                                    Building block global validation errors
                                                    <div class="float-end">
                                                        <span class="badge text-bg-danger me-2">Failed</span>
                                                    </div>
                                                </div>
                                                <div class="card-text text-danger">
                                                    % for subsection_title, section in report['globalErrors'].items():
                                                        <div class="font-monospace entry-message section-${e(subsection_title.lower())}">${e(section['message'])}</div>
                                                    % endfor
                                                </div>
                                            </div>
                                        </div>
                                    % endif
                                    % for item in report['items']:
                                        ${render_item(report, item, f"item-{report['bblockId']}-{loop.index + 1}")}
                                    % endfor
                                    % if report.get('transforms'):
                                        <h6 class="mt-3 mb-2 transforms-title">Transforms</h6>
                                        % for item in report['transforms']:
                                            ${render_item(report, item, f"transform-{report['bblockId']}-{loop.index + 1}")}
                                        % endfor
                                    % endif
                                    % if not report.get('items') and not report.get('transforms') and not report.get('globalErrors'):
                                        <div class="alert alert-info mb-0">No tests were found for this building block.</div>
                                    % endif
                                </div>
                            </div>
                        </div>
                    % endfor
                </div>
            % else:
                <div class="alert alert-primary">No building blocks tests were found.</div>
            % endif
        </div>
        <script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.2/dist/js/bootstrap.bundle.min.js" integrity="sha384-C6RzsynM9kWDrMNeT87bh95OGNyZPhcTNXj1NW7RuBCsyN/o0jlpcV8Qyq46cDfL" crossorigin="anonymous"></script>
        <script type="text/javascript">
            window.addEventListener('load', () => {
                const accordionEntries = [...document.querySelectorAll('#bblock-reports .accordion-collapse')];
                document.querySelector('#expand-collapse').addEventListener('click', ev => {
                    ev.preventDefault();
                    if (ev.target.matches('.expand-all')) {
                        accordionEntries.forEach(e => e.classList.add('show'));
                    } else if (ev.target.matches('.collapse-all')) {
                        accordionEntries.forEach(e => e.classList.remove('show'));
                    }
                });
                if (/^#(bblock|item)-/.test(location.hash)) {
                    const highlight = document.querySelector(location.hash.replaceAll('.', '\\.'));
                    if (highlight) {
                        highlight.querySelector('.accordion-collapse').classList.add('show');
                        highlight.classList.add('highlighted');
                    }
                }
                document.addEventListener('click', ev => {
                    if (!ev.target.classList.contains('anchor') || !ev.target.href) {
                      return;
                    }
                    ev.stopPropagation();
                    navigator?.clipboard?.writeText(ev.target.href);
                });
            });
        </script>
    </body>
</html>