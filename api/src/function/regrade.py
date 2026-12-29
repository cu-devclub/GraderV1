import json
from datetime import datetime

import function.grader as grader
from function.publish_job import BANGKOK, build_grading_message, publish_grading_job

def regrade(conn, cursor, isSourceUpdate: bool, QID, LID):
    if QID == None:
        cursor.execute("SELECT QID FROM `question` WHERE LID = %s", (LID))
        for i in cursor.fetchall():
            regrade(conn, cursor, isSourceUpdate, i[0], LID)
        return

    select_query = "SELECT Path FROM addfile WHERE LID = %s"
    cursor.execute(select_query, (LID,))
    result = cursor.fetchall()

    addfiles = [row[0] for row in result]

    # # ADF update but source
    # if not isSourceUpdate:
    query = "SELECT SourcePath FROM `question` WHERE `QID`=%s"
    cursor.execute(query, (QID,))
    result = cursor.fetchone()
    source_path = result[0]

    Qinfo = grader.QinfoGenerate(source_path, addfile=addfiles)
    Qinfo_query = "UPDATE `question` SET `Qinfo`=%s WHERE `QID`=%s"
    cursor.execute(Qinfo_query, (json.dumps(Qinfo), QID))
    conn.commit()

    select_query = """
        SELECT 
            `UID`,
            `SummitedFile`,
            `Timestamp`,
            `OriginalName`,
            `CSYID`
        FROM 
            `submitted` 
        WHERE
            QID = %s
    """
    cursor.execute(select_query, (QID))
    result = cursor.fetchall()

    cursor.execute('''
        SELECT MaxScore
        FROM question
        WHERE QID = %s AND LID = %s
    ''', (QID, LID))
    MSC = cursor.fetchone()
    if not MSC:
        return
    max_score = MSC[0] 

    # commit before publishing so the worker never races this transaction
    for UID, filepath, timestamp, OriginalFileName, CSYID in result:
        # <=> leaves a row alone if the student resubmitted since it was selected
        cursor.execute(
            "UPDATE `submitted` SET `status`='grading' WHERE `UID`=%s AND `QID`=%s AND `Timestamp` <=> %s",
            (UID, QID, timestamp))
    conn.commit()

    for UID, filepath, timestamp, OriginalFileName, CSYID in result:
        try:
            # the submission's own time, so a later resubmission supersedes this job
            upload_time = BANGKOK.localize(timestamp) if timestamp else datetime.now(BANGKOK)
            publish_grading_job(build_grading_message(
                UID, LID, QID, CSYID, source_path, filepath, addfiles, max_score,
                upload_time, OriginalFileName))
        except Exception as e:
            # the row stays 'grading' for the orphan sweep, the exception text may contain the broker URL
            print(f"Failed to enqueue regrade job UID: {UID}, LID: {LID}, QID: {QID}: {type(e).__name__}", flush=True)
