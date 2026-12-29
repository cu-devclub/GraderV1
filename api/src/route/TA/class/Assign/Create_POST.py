import os
import pytz
import json
from datetime import datetime
from flask import request, jsonify

from function.db import get_db
from function.GetCID import GetCID
from function.GetGID import GetGID
from function.loadconfig import UPLOAD_FOLDER
from function.isCET import isCET
import function.grader as grader
from function.safe_filename import safe_component, is_safe_component, within

gmt_timezone = pytz.timezone('Asia/Bangkok')

from flask_jwt_extended import jwt_required, get_jwt_identity

@jwt_required()
def main():
    Email = get_jwt_identity()['email']
    conn = get_db()
    cursor = conn.cursor()

    form = request.form

    Role = str(get_jwt_identity().get('role', '1'))

    if not isCET(conn, cursor, Email, form["CSYID"]):
        return jsonify({
            'success': False,
            'msg': "You don't have permission.",
            'data': {}
        }), 200

    if not str(form.get("CSYID")).isdigit():
        return jsonify({
            'success': False,
            'msg': 'Invalid file name.',
            'data': {}
        }), 400

    if any(not is_safe_component(f.filename) for f in request.files.values()):
        return jsonify({
            'success': False,
            'msg': 'Invalid file name.',
            'data': {}
        }), 400

    try:

        Source_files = [v for k, v in request.files.items() if k.startswith("Source")]
        Release_files = [v for k, v in request.files.items() if k.startswith("Release")]
        Additional_files = [(v, 1 if form.get(f"Hide{k}") == 'true' else 0) for k, v in request.files.items() if k.startswith("Add")]
        AddFileForQinfo = []

        LockOnDue = form["DueDate"] if form['LockOnDue'] == 'true' else None

        # Path = <CSYID>/<LID>/(Addi)
        # Path = <CSYID>/<LID>/Source_(index)_(Source)
        # Path = <CSYID>/<LID>/Release_(index)_(Release)
        
        seleted = [GetGID(conn, cursor, i, form["CSYID"]) if (form["IsGroup"] == 'true') else GetCID(conn, cursor, i, form["CSYID"]) for i in form["Selected"].split(",")]

        GCID = "GID" if (form["IsGroup"] == 'true') else "CID"

        addLab = f"INSERT INTO lab (Lab, Name, Publish, Due, `Lock`, showScoreOnLock, Exam, ExamRule, {GCID}, CSYID, Creator) VALUES " + "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
        cursor.execute(addLab, (form["LabNum"], form["LabName"], form["PubDate"], form["DueDate"], LockOnDue, 1 if form["ShowOnLock"] == 'true' else 0, 1 if form["isExam"] == 'true' else 0, form.get("ExamRule") or None, str(seleted).replace(" ", ""), form["CSYID"], Email))
        conn.commit()

        LID = str(cursor.lastrowid)

        if form["isExam"] == 'true':
            addpin = "INSERT INTO exampin (LID, Pin, `Timestamp`) VALUES (%s, %s, %s)"
            cursor.execute(addpin, (LID, form["ExamPin"], datetime.now(gmt_timezone)))
            conn.commit()

            # TA access for exam mode, only TAs of this class can be granted
            if Role == '2':
                TAAccess = json.loads(form.get("TAAccess") or "[]")
                if TAAccess:
                    cursor.execute(f"""
                        SELECT u.Email
                        FROM user u
                        JOIN classeditor ce ON u.Email = ce.Email
                        WHERE ce.CSYID = %s AND u.Role = '1' AND u.Email IN ({",".join(["%s"]*len(TAAccess))})
                    """, (form["CSYID"], *TAAccess))
                    for (taEmail,) in cursor.fetchall():
                        cursor.execute("INSERT IGNORE INTO taexamaccess (LID, Email) VALUES (%s, %s)", (LID, taEmail))
            else:
                # A TA creating an exam keeps access to it
                cursor.execute("INSERT IGNORE INTO taexamaccess (LID, Email) VALUES (%s, %s)", (LID, Email))
            conn.commit()


        # check path
        AddDirec = os.path.join(UPLOAD_FOLDER, form["CSYID"], LID)
        if not os.path.exists(AddDirec):
            os.makedirs(AddDirec)

        for i, hide in Additional_files:
            AddPath = os.path.join(AddDirec, safe_component(i.filename))
            if not within(AddDirec, AddPath):
                return jsonify({
                    'success': False,
                    'msg': 'Invalid file name.',
                    'data': {}
                }), 400
            i.save(AddPath)
            AddFileForQinfo.append(AddPath)
            addFile = "INSERT INTO addfile (LID, Path, CSYID, Hide) VALUES (%s, %s, %s, %s)"
            cursor.execute(addFile, (LID, AddPath, form["CSYID"], hide))
            conn.commit()

        Question = json.loads(request.form.get('Question'))

        for i in range(int(form["QNum"])):
            PathS = os.path.join(AddDirec, f"Source_{i}_{safe_component(Source_files[i].filename)}")
            PathR = os.path.join(AddDirec, f"Release_{i}_{safe_component(Release_files[i].filename)}")
            if not (within(AddDirec, PathS) and within(AddDirec, PathR)):
                return jsonify({
                    'success': False,
                    'msg': 'Invalid file name.',
                    'data': {}
                }), 400
            Source_files[i].save(PathS)
            Release_files[i].save(PathR)
            Qinfo = grader.QinfoGenerate(PathS, addfile=AddFileForQinfo)
            Qry = "INSERT INTO question (LID, SourcePath, ReleasePath, MaxScore, LastEdit, CSYID, Qinfo) VALUES (%s, %s, %s, %s, %s, %s, %s)"
            cursor.execute(Qry, (LID, PathS, PathR, Question[i]["score"], datetime.now(gmt_timezone), form["CSYID"], json.dumps(Qinfo)))
            conn.commit()
        
        return jsonify({
            'success': True,
            'msg': '',
            'data': ''
        }), 200
    
    except Exception as e:
        print(e)
        conn.rollback()
        return jsonify({
            'success': False,
            'msg': 'Please contact admin',
            'data': e
        }), 200