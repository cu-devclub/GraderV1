import os
from datetime import datetime
from flask import request, jsonify, g

from function.isLock import isLock
from function.isAccess import isAccess
from function.examRule import ruleHash, isRuleAcknowledged

from flask_jwt_extended import jwt_required, get_jwt_identity

@jwt_required()
def main():
    Email = get_jwt_identity()['email']
    public_ip = request.headers.get('X-Real-IP') or request.remote_addr
    try:
        
        # Params
        LID = request.args.get('LID')

        # Create a cursor
        cur = g.db.cursor()

        # Check access
        query = """
            SELECT 
                CASE 
                    WHEN EXISTS (
                        SELECT 1
                        FROM user u
                        JOIN student s ON u.UID = s.UID
                        JOIN lab l ON s.CSYID = l.CSYID
                        WHERE u.Email = %s AND l.LID = %s
                        AND (
                            JSON_CONTAINS(l.CID, CAST(s.CID AS JSON), '$')
                            OR JSON_CONTAINS(l.GID, CAST(s.GID AS JSON), '$')
                        )
                    ) 
                    THEN 1 
                    ELSE 0 
                END AS access;
        """
        cur.execute(query, (Email, LID))
        # Fetch access result
        data = cur.fetchone()

        if not bool(int(data[0])):
            return jsonify({
                'success': False,
                'msg': "You don't have permission to this lab",
                'data': {}
            }), 200
        
        # Fetch lab info
        cur.execute("""
            SELECT 
                l.Lab, l.Name, l.Publish, l.Due,
                CASE 
                    WHEN l.Due <= IFNULL(s.LatestTimestamp, CONVERT_TZ(NOW(), '+00:00', '+07:00')) THEN 1
                    ELSE 0
                END AS Late, 
                Exam,
                l.ExamRule
            FROM lab l
            LEFT JOIN (
                SELECT LID, MAX(Timestamp) AS LatestTimestamp
                FROM submitted
                WHERE UID = %s
                GROUP BY LID
            ) s ON l.LID = s.LID
            WHERE l.LID = %s
        """, (Email.split('@')[0], LID,))
        lab_info_row = cur.fetchone()

        lock = isLock(g.db, cur, LID)

        lab_info = {
            "Lock": lock,
            "Lab": lab_info_row[0],
            "Name": lab_info_row[1],
            "Publish": datetime.strptime(str(lab_info_row[2]), "%Y-%m-%d %H:%M:%S").strftime("%d/%m/%Y %H:%M") if lab_info_row[2] else None,
            "Due": datetime.strptime(str(lab_info_row[3]), "%Y-%m-%d %H:%M:%S").strftime("%d/%m/%Y %H:%M") if lab_info_row[3] else None,
            "Late": bool(int(lab_info_row[4])),
            "Access": isAccess(g.db, cur, public_ip, Email=Email, LID=LID),
            "Exam": lab_info_row[5],
            "RuleAck": isRuleAcknowledged(cur, Email.split('@')[0], LID) if lab_info_row[5] else True
        }
        # rules (markdown) to acknowledge before check-in, plus the name the student must type
        if not lab_info["RuleAck"]:
            cur.execute("SELECT Name FROM user WHERE Email = %s", (Email,))
            name_row = cur.fetchone()
            lab_info["ExamRule"] = lab_info_row[6].strip()
            lab_info["RuleHash"] = ruleHash(lab_info_row[6])
            lab_info["StudentName"] = name_row[0] if name_row else ""


        # Fetch questions and submission information
        cur.execute("""
            SELECT 
                q.QID,
                COALESCE(s.SID, -1) AS SID,
                CASE 
                    WHEN l.showScoreOnLock = 1 AND (l.Lock IS NULL OR CONVERT_TZ(NOW(), '+00:00', '+07:00') < l.Lock) THEN NULL
                    ELSE s.Score
                END AS Score,
                q.MaxScore,
                COALESCE(s.SummitedFile, '') AS Filename,
                COALESCE(s.Timestamp, '') AS Timestamp,
                q.LastEdit,
                COALESCE(s.OriginalName, '') AS OriginalName,
                l.showScoreOnLock,
                s.status
            FROM question q
            LEFT JOIN submitted s ON q.QID = s.QID AND q.LID = s.LID AND s.UID = %s
            LEFT JOIN lab l ON q.LID = l.LID
            WHERE q.LID = %s
            ORDER BY q.QID
        """, (Email.split('@')[0], LID,))
        questions = cur.fetchall()

        questions_list = []
        for q in questions:
            filename = os.path.split(q[4])[-1] if q[4] else ""
            timestamp = datetime.strptime(str(q[5]), "%Y-%m-%d %H:%M:%S").strftime("%d/%m/%Y %H:%M") if q[5] else ""
            late = 1 if timestamp and datetime.strptime(timestamp, "%d/%m/%Y %H:%M") > datetime.strptime(lab_info["Due"], "%d/%m/%Y %H:%M") else 0
            if not timestamp:
                late = -1
                
            questions_list.append({
                "QID": q[0],
                "SMT": {
                    "SID": q[1],
                    "Filename": os.path.split(filename)[-1],
                    "Date": timestamp,
                    "Late": late,
                    "OriginalName": q[7]
                },
                "Date": datetime.strptime(str(q[6]), "%Y-%m-%d %H:%M:%S").strftime("%d/%m/%Y %H:%M"),
                "Score": float("{:.2f}".format(q[2])) if q[2] != None else "-",
                "status": q[9],
                "Max": int(q[3]),
                "hideScore": bool(int(q[8])) and not lock
            })

        # Fetch addfile information
        cur.execute("""
            SELECT ID, Path
            FROM addfile
            WHERE LID = %s AND Hide = 0
        """, (LID,))
        add_files = cur.fetchall()
        add_files_list = [[af[0], os.path.split(af[1])[-1]] for af in add_files]

        # Format the JSON response
        result = {
            "Info": lab_info,
            "Question": questions_list,
            "AddFile": add_files_list
        }

        return jsonify({
            'success': True,
            'msg': "",
            'data': result
        }), 200

    except Exception as e:
        print(e)
        return jsonify({
            'success': False,
            'msg': "Please contact admin!",
            'data': {}
        }), 200
