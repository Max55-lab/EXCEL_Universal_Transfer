*** Settings ***
Documentation     Acceptance scenarios for Universal Importer's JSON contract.
...               Requires: pip install robotframework robotframework-requests
...               Run: robot tests/acceptance/importer.robot
Library           RequestsLibrary
Library           Collections

*** Variables ***
${BASE_URL}       http://127.0.0.1:5000
${TOKEN}          ${EMPTY}
${JOB_ID}         ${0}

*** Keywords ***
Prepare Session
    Create Session    ui    ${BASE_URL}    headers=${HEADERS}    disable_alerts=${TRUE}

Build Headers
    ${h}=    Create Dictionary    Content-Type=application/json
    IF    '${TOKEN}' != ''
        Set To Dictionary    ${h}    Authorization=Bearer ${TOKEN}
    END
    Set Suite Variable    ${HEADERS}    ${h}

*** Test Cases ***
Health Endpoint Is OK
    Build Headers
    Prepare Session
    ${resp}=    GET On Session    ui    /api/health
    Status Should Be    200    ${resp}
    Dictionary Should Contain Key    ${resp.json()}    ok

Retry Failed Requires Reapproval
    [Tags]    contract
    Skip If    ${JOB_ID} == 0    Set JOB_ID to a prepared import job.
    Build Headers
    Prepare Session
    ${resp}=    POST On Session    ui    /api/jobs/${JOB_ID}/retry-failed
    Status Should Be    200    ${resp}
    ${body}=    Set Variable    ${resp.json()}
    IF    ${body.queued_for_reapproval} > 0
        Should Be Equal As Integers    ${body.retried}    0
        Should Be True    ${body.requires_reapproval}
    END
