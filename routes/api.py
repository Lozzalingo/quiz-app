"""
API routes for Quiz App.

JSON endpoints for AJAX requests and real-time updates.
"""
import json
import os
import uuid
from datetime import datetime
from functools import wraps
from flask import Blueprint, jsonify, request, current_app, g
from flask_login import current_user
from werkzeug.utils import secure_filename

from models import db, Game, Round, Team, Answer, ResubmitPermission, BetaRequest, MediaUpload, ChatMessage, RoundBonus, PaymentEvent, Admin
from email_service import send_admin_list_notification
from auth_client import decode_jwt

try:
    from lozzalingo.core import db_log
except ImportError:
    def db_log(*args, **kwargs):
        pass

bp = Blueprint('api', __name__, url_prefix='/api')

ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp'}

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


def _is_sso_admin():
    """Check if the current request has a valid SSO super admin JWT.

    Reads the auth_token cookie or Authorization header. Returns True if
    the JWT is valid and the user is a super admin. Also sets g.auth_user.
    """
    if hasattr(g, 'auth_user') and g.auth_user:
        return g.auth_user.get('is_super_admin', False)

    token = (
        request.cookies.get('auth_token')
        or request.headers.get('Authorization', '').replace('Bearer ', '')
    )
    if not token:
        return False

    payload = decode_jwt(token)
    if payload and payload.get('is_super_admin'):
        g.auth_user = payload
        return True
    return False


def _is_admin_request():
    """Check if the current request is from an admin (SSO or Flask-Login).

    Returns True if authenticated as an SSO super admin or Flask-Login admin.
    """
    if _is_sso_admin():
        return True
    if current_user.is_authenticated and current_user.get_id().startswith('admin_'):
        return True
    return False


def admin_required_api(f):
    """Decorator to require admin authentication for API endpoints.

    Accepts both SSO auth_token (super admin) and legacy Flask-Login admin session.
    """
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not _is_admin_request():
            return jsonify({'success': False, 'error': 'Admin access required'}), 403
        return f(*args, **kwargs)
    return decorated_function


@bp.route('/round/<int:round_id>/questions', methods=['GET'])
@admin_required_api
def get_questions(round_id):
    """Get questions for a round."""
    round_obj = Round.query.get_or_404(round_id)
    return jsonify({
        'success': True,
        'questions': round_obj.get_questions()
    })


@bp.route('/round/<int:round_id>/questions', methods=['POST'])
@admin_required_api
def update_questions(round_id):
    """Update questions for a round."""
    from utils import calculate_points_for_answer

    round_obj = Round.query.get_or_404(round_id)

    data = request.get_json()
    if not data or 'questions' not in data:
        return jsonify({'success': False, 'error': 'No questions provided'}), 400

    # Get old questions to compare estimate configs
    old_questions = round_obj.get_questions()
    old_questions_map = {q.get('id'): q for q in old_questions}

    new_questions = data['questions']

    # Track questions that need re-scoring
    questions_to_rescore = []

    for new_q in new_questions:
        q_id = new_q.get('id')
        q_type = new_q.get('type', 'text')

        if q_type == 'estimate' and q_id in old_questions_map:
            old_q = old_questions_map[q_id]
            old_estimate = old_q.get('estimate', {})
            new_estimate = new_q.get('estimate', {})

            # Check if estimate config changed (correct answer or point values)
            if (old_estimate.get('correct_answer') != new_estimate.get('correct_answer') or
                old_estimate.get('points_exact') != new_estimate.get('points_exact') or
                old_estimate.get('points_10') != new_estimate.get('points_10') or
                old_estimate.get('points_20') != new_estimate.get('points_20') or
                old_estimate.get('points_30') != new_estimate.get('points_30')):
                questions_to_rescore.append(new_q)

        elif q_type == 'pairing' and q_id in old_questions_map:
            old_q = old_questions_map[q_id]
            old_pairing = old_q.get('pairing', {})
            new_pairing = new_q.get('pairing', {})

            # Re-score if correct pairs or points per pair changed
            if (old_pairing.get('correct_pairs') != new_pairing.get('correct_pairs') or
                old_pairing.get('points_per_pair') != new_pairing.get('points_per_pair')):
                questions_to_rescore.append(new_q)

        elif q_type in ('text', 'number', 'radio') and q_id in old_questions_map:
            old_q = old_questions_map[q_id]
            # Re-score if validation pattern, correct answer, tiered answers or base points changed
            if (old_q.get('validation') != new_q.get('validation') or
                old_q.get('correct_answer') != new_q.get('correct_answer') or
                old_q.get('tiered_answers') != new_q.get('tiered_answers') or
                old_q.get('points') != new_q.get('points') or
                old_q.get('penalty_points') != new_q.get('penalty_points')):
                questions_to_rescore.append(new_q)

        elif q_type == 'vote' and q_id in old_questions_map:
            old_q = old_questions_map[q_id]
            # Re-score when winner (correct_answer) or base points change
            if (old_q.get('correct_answer') != new_q.get('correct_answer') or
                old_q.get('points') != new_q.get('points')):
                questions_to_rescore.append(new_q)

        elif q_type == 'betting' and q_id in old_questions_map:
            old_q = old_questions_map[q_id]
            old_betting = old_q.get('betting', {})
            new_betting = new_q.get('betting', {})
            # Re-score when results or multipliers change
            if (old_q.get('betting_results') != new_q.get('betting_results') or
                old_betting.get('multipliers') != new_betting.get('multipliers')):
                questions_to_rescore.append(new_q)

    round_obj.set_questions(new_questions)

    # Re-score answers for questions whose scoring config changed
    from utils import apply_round_deduplication
    rescored_teams = set()
    for q in questions_to_rescore:
        q_id = q.get('id')
        answers = Answer.query.filter_by(round_id=round_id, question_id=q_id).all()
        for answer in answers:
            new_points = calculate_points_for_answer(q, answer.answer_text)
            if answer.points != new_points:
                answer.points = new_points
                rescored_teams.add(answer.team_id)

    # Re-apply deduplication for all affected teams
    for tid in rescored_teams:
        apply_round_deduplication(tid, round_id, new_questions, Answer)

    db.session.commit()

    # Emit socket events if any answers were rescored
    if rescored_teams:
        try:
            from app import socketio
            game_id = round_obj.game_id
            # Notify spreadsheet room to refresh
            socketio.emit('answers_rescored', {
                'round_id': round_id,
                'team_ids': list(rescored_teams)
            }, room=f'spreadsheet_{game_id}')
            # Notify game room for score updates
            socketio.emit('score_updated', {
                'team_ids': list(rescored_teams)
            }, room=f'game_{game_id}')
        except Exception as e:
            print(f'[API] Error emitting rescore events: {e}')

    return jsonify({'success': True})


@bp.route('/round/<int:round_id>/toggle', methods=['POST'])
@admin_required_api
def toggle_round(round_id):
    """Toggle round open/closed status."""
    round_obj = Round.query.get_or_404(round_id)

    round_obj.is_open = not round_obj.is_open
    db.session.commit()

    # Emit socket event to notify players
    try:
        from app import socketio
        game_id = round_obj.game_id
        print(f'[API] toggle_round: Emitting round_status_changed to game_{game_id}, round_id={round_id}, is_open={round_obj.is_open}')
        socketio.emit('round_status_changed', {
            'round_id': round_id,
            'is_open': round_obj.is_open
        }, room=f'game_{game_id}')
        print(f'[API] toggle_round: Socket emit completed')
    except Exception as e:
        print(f'[API] Error emitting round_status_changed: {e}')

    return jsonify({
        'success': True,
        'is_open': round_obj.is_open
    })


@bp.route('/round/<int:round_id>/name', methods=['PUT'])
@admin_required_api
def update_round_name(round_id):
    """Update round name."""
    round_obj = Round.query.get_or_404(round_id)

    data = request.get_json()
    if not data or 'name' not in data:
        return jsonify({'success': False, 'error': 'No name provided'}), 400

    new_name = data['name'].strip()
    if not new_name:
        return jsonify({'success': False, 'error': 'Name cannot be empty'}), 400

    round_obj.name = new_name
    db.session.commit()

    return jsonify({
        'success': True,
        'name': round_obj.name
    })


@bp.route('/game/<int:game_id>/rounds/reorder', methods=['POST'])
@admin_required_api
def reorder_rounds(game_id):
    """Reorder rounds within a game."""
    game = Game.query.get_or_404(game_id)

    data = request.get_json()
    if not data or 'order' not in data:
        return jsonify({'success': False, 'error': 'No order provided'}), 400

    # order is a list of {id, order, parent_id} objects
    order_data = data['order']

    for item in order_data:
        round_obj = Round.query.get(item['id'])
        if round_obj and round_obj.game_id == game.id:
            round_obj.order = item['order']
            # Update parent_id if provided (for moving between levels)
            if 'parent_id' in item:
                round_obj.parent_id = item['parent_id']

    db.session.commit()

    # Emit socket event for spreadsheet to update
    try:
        from app import socketio
        socketio.emit('rounds_reordered', {
            'game_id': game_id
        }, room=f'spreadsheet_{game_id}')
    except Exception:
        pass

    return jsonify({'success': True})


@bp.route('/round/<int:round_id>/question/<question_id>', methods=['PATCH'])
@admin_required_api
def update_question(round_id, question_id):
    """Update a question's text, validation, or correct_answer (syncs to form)."""
    from utils import calculate_points_for_answer

    round_obj = Round.query.get_or_404(round_id)

    data = request.get_json()
    if not data:
        return jsonify({'success': False, 'error': 'No data provided'}), 400

    questions = round_obj.get_questions()
    updated_question = None
    for q in questions:
        if q.get('id') == question_id:
            if 'text' in data:
                q['text'] = data['text']
            if 'validation' in data:
                q['validation'] = data['validation']
            if 'correct_answer' in data:
                q['correct_answer'] = data['correct_answer']
            if 'option_points' in data:
                q['option_points'] = data['option_points']
                q['custom_option_points'] = True
            if 'tiered_answers' in data:
                q['tiered_answers'] = data['tiered_answers']
            updated_question = q
            break

    round_obj.set_questions(questions)

    # Re-score all existing answers for this question if scoring config changed
    if updated_question and ('validation' in data or 'correct_answer' in data or 'tiered_answers' in data):
        from utils import apply_round_deduplication
        answers = Answer.query.filter_by(round_id=round_id, question_id=question_id).all()
        affected_teams = set()
        for answer in answers:
            new_points = calculate_points_for_answer(updated_question, answer.answer_text)
            answer.points = new_points
            affected_teams.add(answer.team_id)

        # Re-apply deduplication for affected teams
        for tid in affected_teams:
            apply_round_deduplication(tid, round_id, questions, Answer)

    db.session.commit()

    return jsonify({'success': True})


@bp.route('/round/<int:round_id>/question/<question_id>/vote_tally', methods=['GET'])
@admin_required_api
def get_vote_tally(round_id, question_id):
    """Return vote counts per option for a vote-type question."""
    round_obj = Round.query.get_or_404(round_id)
    questions = round_obj.get_questions()
    question = next((q for q in questions if str(q.get('id')) == str(question_id)), None)
    if not question or question.get('type') != 'vote':
        return jsonify({'success': False, 'error': 'Not a vote question'}), 400

    options = [o.strip() for o in (question.get('options') or '').split(',') if o.strip()]
    tally = {opt: 0 for opt in options}
    predict_tally = {opt: 0 for opt in options}

    answers = Answer.query.filter_by(round_id=round_id, question_id=question_id).all()
    for answer in answers:
        if not answer.answer_text:
            continue
        try:
            import json as _json
            data = _json.loads(answer.answer_text)
            vote = data.get('vote', '').strip()
            predict = data.get('predict', '').strip()
            if vote in tally:
                tally[vote] += 1
            if predict in predict_tally:
                predict_tally[predict] += 1
        except (ValueError, TypeError):
            pass

    return jsonify({
        'success': True,
        'options': options,
        'vote_tally': tally,
        'predict_tally': predict_tally,
        'correct_answer': question.get('correct_answer', ''),
        'total_votes': len(answers)
    })


@bp.route('/game/<int:game_id>/answers', methods=['GET'])
@admin_required_api
def get_game_answers(game_id):
    """Get all answers for a game (for spreadsheet view).

    Returns one row per team with all answers as columns.
    Format: team_name, total_score, bonus_total, [round1_q1, round1_q2, ..., round1_points], [round2_q1, ...], etc.
    """
    game = Game.query.get_or_404(game_id)

    # Get rounds in proper hierarchical order (parent followed by children)
    top_level_rounds = Round.query.filter_by(game_id=game.id, parent_id=None).order_by(Round.order).all()
    rounds = []
    for parent in top_level_rounds:
        rounds.append(parent)
        # Add children right after their parent
        children = Round.query.filter_by(parent_id=parent.id).order_by(Round.order).all()
        rounds.extend(children)

    teams = Team.query.filter_by(game_id=game.id).order_by(Team.name).all()

    # Build column definitions for the frontend
    columns = []
    for round_obj in rounds:
        questions = round_obj.get_questions()
        round_cols = {
            'round_id': round_obj.id,
            'round_name': round_obj.name,
            'parent_id': round_obj.parent_id,
            'questions': []
        }
        for q in questions:
            q_data = {
                'id': q.get('id', ''),
                'text': q.get('text', ''),
                'type': q.get('type', 'text'),
                'validation': q.get('validation', ''),
                'correct_answer': q.get('correct_answer', '')
            }
            if q.get('custom_option_points'):
                q_data['custom_option_points'] = True
                q_data['option_points'] = q.get('option_points', {})
                q_data['options'] = q.get('options', '')
            round_cols['questions'].append(q_data)
        columns.append(round_cols)

    # Get custom columns for this game
    custom_columns = game.get_custom_columns()

    # Build team rows
    team_rows = []
    for idx, team in enumerate(teams, 1):
        custom_scores = team.get_custom_scores()
        custom_total = sum(custom_scores.values()) if custom_scores else 0

        row = {
            'position': idx,
            'team_id': team.id,
            'team_name': team.name,
            'created_at': team.created_at.isoformat(),
            'total_score': 0,
            'total_bonus': 0,
            'total_penalty': 0,
            'custom_scores': custom_scores,
            'tab_away_seconds': team.tab_away_seconds or 0,
            'tab_penalty_points': team.tab_penalty_points,
            'manual_penalty_points': team.manual_penalty_points or 0,
            'tab_switch_count': team.tab_switch_count or 0,
            'login_count': team.login_count or 0,
            'logout_count': team.logout_count or 0,
            'rounds': {}
        }

        grand_total = 0
        total_bonus = 0
        total_penalty = 0

        for round_obj in rounds:
            questions = round_obj.get_questions()
            round_data = {
                'answers': {},
                'round_points': 0
            }

            for q in questions:
                q_id = q.get('id', '')
                answer = Answer.query.filter_by(
                    team_id=team.id,
                    round_id=round_obj.id,
                    question_id=q_id
                ).first()

                if answer:
                    answer_data = {
                        'answer_id': answer.id,
                        'text': answer.answer_text or '',
                        'points': answer.points or 0,
                        'bonus': answer.bonus_points or 0,
                        'penalty': answer.penalty_points or 0,
                        'notes': answer.notes or ''
                    }
                    # Include media URL for photo_video answers
                    if answer.answer_text and answer.answer_text.startswith('[media:'):
                        try:
                            media_id = int(answer.answer_text.replace('[media:', '').replace(']', ''))
                            media = MediaUpload.query.get(media_id)
                            if media and media.storage_url:
                                answer_data['media_url'] = media.storage_url
                                answer_data['media_type'] = media.file_type
                        except (ValueError, TypeError):
                            pass
                    round_data['answers'][q_id] = answer_data
                    round_data['round_points'] += (answer.points or 0)
                    total_bonus += (answer.bonus_points or 0)
                    total_penalty += (answer.penalty_points or 0)
                else:
                    round_data['answers'][q_id] = {
                        'answer_id': None,
                        'text': '',
                        'points': 0,
                        'bonus': 0,
                        'penalty': 0,
                        'notes': ''
                    }

            row['rounds'][round_obj.id] = round_data
            grand_total += round_data['round_points']

        row['total_score'] = grand_total + total_bonus - total_penalty + custom_total - team.tab_penalty_points - (team.manual_penalty_points or 0)
        row['total_bonus'] = total_bonus
        row['total_penalty'] = total_penalty

        team_rows.append(row)

    # Sort by total score descending and update positions
    team_rows.sort(key=lambda x: x['total_score'], reverse=True)
    for idx, row in enumerate(team_rows, 1):
        row['position'] = idx

    return jsonify({
        'success': True,
        'columns': columns,
        'custom_columns': custom_columns,
        'teams': team_rows
    })


@bp.route('/answer/<int:answer_id>/text', methods=['POST'])
@admin_required_api
def update_answer_text(answer_id):
    """Update answer text and re-score."""
    from utils import calculate_points_for_answer

    answer = Answer.query.get_or_404(answer_id)
    round_obj = answer.round
    game_id = round_obj.game_id

    data = request.get_json()
    if not data or 'text' not in data:
        return jsonify({'success': False, 'error': 'Text required'}), 400

    answer.answer_text = data['text']

    # Re-score based on question config
    questions = round_obj.get_questions()
    for q in questions:
        if q.get('id') == answer.question_id:
            answer.points = calculate_points_for_answer(q, answer.answer_text)
            break

    # Re-apply deduplication for this team in this round
    from utils import apply_round_deduplication
    apply_round_deduplication(answer.team_id, round_obj.id, questions, Answer)

    db.session.commit()

    # Emit Socket.IO event
    try:
        from app import socketio
        score_payload = {'answer_id': answer.id}
        socketio.emit('score_updated', score_payload, room=f'spreadsheet_{game_id}')
        socketio.emit('score_updated', score_payload, room=f'game_{game_id}')
        socketio.emit('answer_score_updated', {
            'round_id': answer.round_id,
            'question_id': answer.question_id,
            'team_id': answer.team_id,
            'points': answer.points
        }, room=f'game_{game_id}')
    except Exception:
        pass

    return jsonify({
        'success': True,
        'points': answer.points
    })


@bp.route('/answer/create', methods=['POST'])
@admin_required_api
def create_answer():
    """Create a new answer for a team/question."""
    from utils import calculate_points_for_answer

    data = request.get_json()
    if not data:
        return jsonify({'success': False, 'error': 'No data provided'}), 400

    team_id = data.get('team_id')
    round_id = data.get('round_id')
    question_id = data.get('question_id')
    text = data.get('text', '')

    if not all([team_id, round_id, question_id]):
        return jsonify({'success': False, 'error': 'Missing required fields'}), 400

    # Check if answer already exists
    existing = Answer.query.filter_by(
        team_id=team_id,
        round_id=round_id,
        question_id=question_id
    ).first()

    if existing:
        # Update existing
        existing.answer_text = text
        answer = existing
    else:
        # Create new
        answer = Answer(
            team_id=team_id,
            round_id=round_id,
            question_id=question_id,
            answer_text=text
        )
        db.session.add(answer)

    # Score the answer
    round_obj = Round.query.get(round_id)
    if round_obj:
        questions = round_obj.get_questions()
        for q in questions:
            if q.get('id') == question_id:
                answer.points = calculate_points_for_answer(q, text)
                break

        # Re-apply deduplication for this team in this round
        from utils import apply_round_deduplication
        db.session.flush()
        apply_round_deduplication(team_id, round_id, questions, Answer)

    db.session.commit()

    # Emit Socket.IO event
    try:
        from app import socketio
        socketio.emit('score_updated', {
            'answer_id': answer.id
        }, room=f'spreadsheet_{round_obj.game_id}')
    except Exception:
        pass

    return jsonify({
        'success': True,
        'answer_id': answer.id,
        'points': answer.points
    })


@bp.route('/answer/<int:answer_id>/score', methods=['POST'])
@admin_required_api
def update_answer_score(answer_id):
    """Update score for an answer."""
    answer = Answer.query.get_or_404(answer_id)
    game_id = answer.round.game_id

    data = request.get_json()
    if not data:
        return jsonify({'success': False, 'error': 'No data provided'}), 400

    if 'points' in data:
        answer.points = float(data['points'])
    if 'bonus_points' in data:
        answer.bonus_points = float(data['bonus_points'])
    if 'penalty_points' in data:
        answer.penalty_points = float(data['penalty_points'])
    if 'notes' in data:
        answer.notes = data['notes']

    db.session.commit()

    # Emit Socket.IO event for real-time spreadsheet sync
    try:
        from app import socketio
        score_payload = {
            'answer_id': answer.id,
            'points': answer.points,
            'bonus_points': answer.bonus_points,
            'penalty_points': answer.penalty_points,
            'notes': answer.notes,
            'total': answer.total_points
        }
        socketio.emit('score_updated', score_payload, room=f'spreadsheet_{game_id}')
        socketio.emit('score_updated', score_payload, room=f'game_{game_id}')
        # Also emit detailed event for players viewing their answers
        socketio.emit('answer_score_updated', {
            'round_id': answer.round_id,
            'question_id': answer.question_id,
            'team_id': answer.team_id,
            'points': answer.points
        }, room=f'game_{game_id}')
    except Exception:
        pass  # Socket.IO not available

    return jsonify({
        'success': True,
        'total': answer.total_points
    })


@bp.route('/game/<int:game_id>/teams', methods=['GET'])
@admin_required_api
def get_game_teams(game_id):
    """Get all teams for a game."""
    game = Game.query.get_or_404(game_id)
    teams = Team.query.filter_by(game_id=game.id).order_by(Team.name).all()

    return jsonify({
        'success': True,
        'teams': [{
            'id': team.id,
            'name': team.name,
            'created_at': team.created_at.isoformat()
        } for team in teams]
    })


@bp.route('/game/<int:game_id>/leaderboard', methods=['GET'])
def get_leaderboard(game_id):
    """Get leaderboard for a game (public endpoint).

    Scores are hidden per-team when they have submitted answers to a closed round.
    Once game.is_finished is True, scores are revealed for everyone.
    """
    game = Game.query.get_or_404(game_id)
    teams = Team.query.filter_by(game_id=game.id).all()

    # Check if scores should be hidden for the requesting team
    # Get team_id from query param (for team-specific hiding)
    requesting_team_id = request.args.get('team_id', type=int)

    # If game is finished, always show scores
    if game.is_finished:
        scores_hidden = False
    elif requesting_team_id:
        # Check if this team has submitted answers to the FINAL round
        # Scores are hidden only when team has submitted to the last round (by order)

        # Get the final round (last by order, excluding parent rounds with children)
        all_rounds = Round.query.filter_by(game_id=game.id).order_by(Round.order.desc()).all()

        # Find the final "leaf" round (one that has no children)
        final_round = None
        for r in all_rounds:
            # Check if this round has children (is a parent)
            has_children = Round.query.filter_by(parent_id=r.id).first() is not None
            if not has_children:
                final_round = r
                break

        if final_round:
            # Check if team submitted to the final round
            submitted_to_final = Answer.query.filter_by(
                team_id=requesting_team_id,
                round_id=final_round.id
            ).first()
            scores_hidden = submitted_to_final is not None
        else:
            # No final round - show scores
            scores_hidden = False
    else:
        # No team_id provided (admin view) - show scores
        scores_hidden = False

    if scores_hidden:
        return jsonify({
            'success': True,
            'leaderboard': [],
            'is_finished': False,
            'scores_hidden': True,
            'message': 'Scores are hidden until the quiz master reveals them!'
        })

    leaderboard = []
    for team in teams:
        # Sum scores from all rounds (real-time)
        total_points = db.session.query(
            db.func.coalesce(db.func.sum(Answer.points), 0) +
            db.func.coalesce(db.func.sum(Answer.bonus_points), 0) -
            db.func.coalesce(db.func.sum(Answer.penalty_points), 0)
        ).filter(
            Answer.team_id == team.id
        ).scalar() or 0

        # Add custom scores
        custom_scores = team.get_custom_scores()
        custom_total = sum(custom_scores.values()) if custom_scores else 0

        # Subtract tab penalty
        tab_penalty = team.tab_penalty_points

        leaderboard.append({
            'team_name': team.name,
            'total_points': float(total_points) + custom_total - tab_penalty
        })

    leaderboard.sort(key=lambda x: x['total_points'], reverse=True)

    return jsonify({
        'success': True,
        'leaderboard': leaderboard,
        'is_finished': game.is_finished,
        'scores_hidden': False
    })


@bp.route('/game/<int:game_id>/custom_columns', methods=['GET'])
@admin_required_api
def get_custom_columns(game_id):
    """Get custom columns for a game."""
    game = Game.query.get_or_404(game_id)
    return jsonify({
        'success': True,
        'columns': game.get_custom_columns()
    })


@bp.route('/game/<int:game_id>/custom_columns', methods=['POST'])
@admin_required_api
def add_custom_column(game_id):
    """Add a custom column to a game."""
    game = Game.query.get_or_404(game_id)

    data = request.get_json()
    if not data or 'name' not in data:
        return jsonify({'success': False, 'error': 'Column name required'}), 400

    columns = game.get_custom_columns()
    # Generate unique ID
    col_id = f"custom_{len(columns) + 1}_{int(datetime.now().timestamp())}"

    columns.append({
        'id': col_id,
        'name': data['name']
    })

    game.set_custom_columns(columns)
    db.session.commit()

    # Emit Socket.IO event
    try:
        from app import socketio
        socketio.emit('columns_updated', {
            'game_id': game_id
        }, room=f'spreadsheet_{game_id}')
    except Exception:
        pass

    return jsonify({
        'success': True,
        'column': {'id': col_id, 'name': data['name']}
    })


@bp.route('/game/<int:game_id>/custom_columns/<col_id>', methods=['DELETE'])
@admin_required_api
def delete_custom_column(game_id, col_id):
    """Delete a custom column from a game."""
    game = Game.query.get_or_404(game_id)

    columns = game.get_custom_columns()
    columns = [c for c in columns if c['id'] != col_id]
    game.set_custom_columns(columns)

    # Remove this column from all team scores
    teams = Team.query.filter_by(game_id=game_id).all()
    for team in teams:
        scores = team.get_custom_scores()
        if col_id in scores:
            del scores[col_id]
            team.set_custom_scores(scores)

    db.session.commit()

    # Emit Socket.IO event
    try:
        from app import socketio
        socketio.emit('columns_updated', {
            'game_id': game_id
        }, room=f'spreadsheet_{game_id}')
    except Exception:
        pass

    return jsonify({'success': True})


@bp.route('/game/<int:game_id>/custom_columns/<col_id>', methods=['PATCH'])
@admin_required_api
def rename_custom_column(game_id, col_id):
    """Rename a custom column."""
    game = Game.query.get_or_404(game_id)

    data = request.get_json()
    if not data or 'name' not in data:
        return jsonify({'success': False, 'error': 'Name required'}), 400

    columns = game.get_custom_columns()
    for col in columns:
        if col['id'] == col_id:
            col['name'] = data['name']
            break

    game.set_custom_columns(columns)
    db.session.commit()

    # Emit Socket.IO event
    try:
        from app import socketio
        socketio.emit('columns_updated', {
            'game_id': game_id
        }, room=f'spreadsheet_{game_id}')
    except Exception:
        pass

    return jsonify({'success': True})


@bp.route('/team/<int:team_id>/custom_score', methods=['POST'])
@admin_required_api
def update_custom_score(team_id):
    """Update a custom score for a team."""
    team = Team.query.get_or_404(team_id)
    game_id = team.game_id

    data = request.get_json()
    if not data or 'column_id' not in data:
        return jsonify({'success': False, 'error': 'Column ID required'}), 400

    scores = team.get_custom_scores()
    scores[data['column_id']] = float(data.get('value', 0))
    team.set_custom_scores(scores)
    db.session.commit()

    # Emit Socket.IO event
    try:
        from app import socketio
        socketio.emit('score_updated', {
            'team_id': team_id,
            'column_id': data['column_id'],
            'value': scores[data['column_id']]
        }, room=f'spreadsheet_{game_id}')
    except Exception:
        pass

    return jsonify({
        'success': True,
        'value': scores[data['column_id']]
    })


@bp.route('/upload/image', methods=['POST'])
@admin_required_api
def upload_image():
    """Upload an image for a question."""
    if 'image' not in request.files:
        return jsonify({'success': False, 'error': 'No image provided'}), 400

    file = request.files['image']
    if file.filename == '':
        return jsonify({'success': False, 'error': 'No file selected'}), 400

    if not allowed_file(file.filename):
        return jsonify({'success': False, 'error': 'Invalid file type'}), 400

    # Generate unique filename
    ext = file.filename.rsplit('.', 1)[1].lower()
    filename = f"{uuid.uuid4().hex}.{ext}"

    content_types = {
        'png': 'image/png',
        'jpg': 'image/jpeg',
        'jpeg': 'image/jpeg',
        'gif': 'image/gif',
        'webp': 'image/webp',
        'svg': 'image/svg+xml',
    }
    content_type = content_types.get(ext, 'application/octet-stream')

    # Upload to DO Spaces so images persist across container rebuilds
    try:
        from storage import upload_fileobj_to_spaces
        from flask import current_app
        folder = current_app.config.get('DO_SPACES_FOLDER', 'fat-big-quiz')
        storage_key = f'{folder}/question-images/{filename}'
        url = upload_fileobj_to_spaces(file, storage_key, content_type=content_type)
    except Exception as e:
        db_log('error', 'api', f'Question image upload to Spaces failed: {e}', {'filename': filename})
        return jsonify({'success': False, 'error': 'Image upload failed. Please try again.'}), 500

    return jsonify({
        'success': True,
        'url': url
    })


@bp.route('/round/<int:round_id>/submissions', methods=['GET'])
@admin_required_api
def get_round_submissions(round_id):
    """Get submission status for all teams in a round."""
    round_obj = Round.query.get_or_404(round_id)
    game = round_obj.game
    teams = Team.query.filter_by(game_id=game.id).order_by(Team.name).all()

    # Get all resubmit permissions for this round
    resubmit_perms = {p.team_id for p in ResubmitPermission.query.filter_by(round_id=round_id).all()}

    submissions = []
    for team in teams:
        has_submitted = Answer.query.filter_by(
            team_id=team.id,
            round_id=round_id
        ).first() is not None

        can_resubmit = team.id in resubmit_perms

        submissions.append({
            'team_id': team.id,
            'team_name': team.name,
            'submitted': has_submitted,
            'can_resubmit': can_resubmit
        })

    return jsonify({
        'success': True,
        'submissions': submissions
    })


@bp.route('/round/<int:round_id>/team/<int:team_id>/clear', methods=['POST'])
@admin_required_api
def clear_team_submission(round_id, team_id):
    """Allow a team to resubmit their answers for a round."""
    round_obj = Round.query.get_or_404(round_id)
    team = Team.query.get_or_404(team_id)
    game = round_obj.game

    # Verify team belongs to this game
    if team.game_id != game.id:
        return jsonify({'success': False, 'error': 'Team not in this game'}), 400

    # Create or update resubmit permission (don't delete answers)
    existing = ResubmitPermission.query.filter_by(
        team_id=team_id,
        round_id=round_id
    ).first()

    if not existing:
        permission = ResubmitPermission(
            team_id=team_id,
            round_id=round_id
        )
        db.session.add(permission)
        db.session.commit()

    # Emit Socket.IO event
    try:
        from app import socketio
        # Notify the team they can resubmit
        socketio.emit('submission_cleared', {
            'round_id': round_id,
            'team_id': team_id
        }, room=f'game_{game.id}')
    except Exception:
        pass

    return jsonify({
        'success': True,
        'message': f'Allowed {team.name} to resubmit'
    })


@bp.route('/round/<int:round_id>/reset-all', methods=['POST'])
@admin_required_api
def reset_round_all_teams(round_id):
    """Allow ALL teams to resubmit their answers for a round."""
    round_obj = Round.query.get_or_404(round_id)
    game = round_obj.game

    # Get all teams in this game
    teams = Team.query.filter_by(game_id=game.id).all()

    count = 0
    for team in teams:
        # Create resubmit permission if doesn't exist
        existing = ResubmitPermission.query.filter_by(
            team_id=team.id,
            round_id=round_id
        ).first()

        if not existing:
            permission = ResubmitPermission(
                team_id=team.id,
                round_id=round_id
            )
            db.session.add(permission)
            count += 1

    db.session.commit()

    # Emit Socket.IO event to notify all teams
    try:
        from app import socketio
        socketio.emit('round_reset', {
            'round_id': round_id
        }, room=f'game_{game.id}')
    except Exception:
        pass

    return jsonify({
        'success': True,
        'message': f'Allowed {count} teams to resubmit',
        'count': count
    })


def team_required_api(f):
    """Decorator to require team authentication for API endpoints."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not current_user.is_authenticated:
            return jsonify({'success': False, 'error': 'Not authenticated'}), 401
        if not current_user.get_id().startswith('team_'):
            return jsonify({'success': False, 'error': 'Team access required'}), 403
        return f(*args, **kwargs)
    return decorated_function


@bp.route('/team/update-name', methods=['POST'])
@team_required_api
def update_team_name():
    """Update the current team's name."""
    team = Team.query.get(int(current_user.get_id().split('_')[1]))
    if not team:
        return jsonify({'success': False, 'error': 'Team not found'}), 404

    data = request.get_json()
    if not data or 'name' not in data:
        return jsonify({'success': False, 'error': 'Name required'}), 400

    new_name = data['name'].strip()
    if not new_name:
        return jsonify({'success': False, 'error': 'Name cannot be empty'}), 400

    # Check if name is already taken by another team in this game
    existing = Team.query.filter_by(game_id=team.game_id, name=new_name).first()
    if existing and existing.id != team.id:
        return jsonify({'success': False, 'error': 'Team name already taken'}), 400

    team.name = new_name
    db.session.commit()

    return jsonify({'success': True})


@bp.route('/team/update-password', methods=['POST'])
@team_required_api
def update_team_password():
    """Update the current team's password."""
    team = Team.query.get(int(current_user.get_id().split('_')[1]))
    if not team:
        return jsonify({'success': False, 'error': 'Team not found'}), 404

    data = request.get_json()
    if not data:
        return jsonify({'success': False, 'error': 'No data provided'}), 400

    current_password = data.get('current_password', '')
    new_password = data.get('new_password', '')

    if not current_password or not new_password:
        return jsonify({'success': False, 'error': 'Both current and new password required'}), 400

    # Verify current password
    if not team.check_password(current_password):
        return jsonify({'success': False, 'error': 'Current password is incorrect'}), 400

    # Set new password
    team.set_password(new_password)
    db.session.commit()

    return jsonify({'success': True})


@bp.route('/team/round/<int:round_id>/scores', methods=['GET'])
@team_required_api
def get_team_round_scores(round_id):
    """Get scores for a team's answers in a round (for showing correct/incorrect)."""
    team = Team.query.get(int(current_user.get_id().split('_')[1]))
    if not team:
        return jsonify({'success': False, 'error': 'Team not found'}), 404

    round_obj = Round.query.get_or_404(round_id)

    # Verify team belongs to this game
    if team.game_id != round_obj.game_id:
        return jsonify({'success': False, 'error': 'Access denied'}), 403

    # Get all answers for this team in this round
    answers = Answer.query.filter_by(team_id=team.id, round_id=round_id).all()

    scores = {}
    for answer in answers:
        scores[answer.question_id] = answer.points or 0

    return jsonify({
        'success': True,
        'scores': scores
    })


@bp.route('/team/round/<int:round_id>/ordering-results/<question_id>', methods=['GET'])
@team_required_api
def get_ordering_results(round_id, question_id):
    """Get per-slot ordering results for a question."""
    import json
    team = Team.query.get(int(current_user.get_id().split('_')[1]))
    if not team:
        return jsonify({'success': False, 'error': 'Team not found'}), 404

    round_obj = Round.query.get_or_404(round_id)

    # Verify team belongs to this game
    if team.game_id != round_obj.game_id:
        return jsonify({'success': False, 'error': 'Unauthorized'}), 403

    # Get the question config
    questions = round_obj.get_questions()
    question = None
    for q in questions:
        if q.get('id') == question_id:
            question = q
            break

    if not question or question.get('type') != 'ordering':
        return jsonify({'success': False, 'error': 'Ordering question not found'}), 404

    # Get the answer
    answer = Answer.query.filter_by(
        team_id=team.id,
        round_id=round_id,
        question_id=question_id
    ).first()

    if not answer:
        return jsonify({'success': True, 'results': [], 'points': 0})

    ordering_config = question.get('ordering', {})
    correct_items = ordering_config.get('items', [])

    try:
        player_order = json.loads(answer.answer_text) if answer.answer_text else []
    except (json.JSONDecodeError, TypeError):
        player_order = []

    slot_results = []
    for player_pos, player_item in enumerate(player_order):
        if player_item and player_item in correct_items:
            correct_pos = correct_items.index(player_item)
            distance = abs(player_pos - correct_pos)
            if distance == 0:
                slot_results.append({'item': player_item, 'status': 'correct'})
            elif distance == 1:
                slot_results.append({'item': player_item, 'status': 'adjacent'})
            else:
                slot_results.append({'item': player_item, 'status': 'wrong'})
        else:
            slot_results.append({'item': player_item or '', 'status': 'wrong'})

    return jsonify({
        'success': True,
        'results': slot_results,
        'points': answer.points or 0
    })


@bp.route('/team/get-away-time', methods=['GET'])
@team_required_api
def get_away_time():
    """Get current away time for the team."""
    team = Team.query.get(int(current_user.get_id().split('_')[1]))
    if not team:
        return jsonify({'success': False, 'error': 'Team not found'}), 404

    game = team.game

    return jsonify({
        'success': True,
        'total_away_seconds': team.tab_away_seconds or 0,
        'penalty_points': team.tab_penalty_points,
        'tracking_enabled': game.tab_penalty_enabled if game else True
    })


@bp.route('/team/tick-away-time', methods=['POST'])
@team_required_api
def tick_away_time():
    """Add 1 second to away time. Called every second while player is away.

    Checks if tracking is enabled before adding time.
    Broadcasts update to all connected clients.
    """
    team = Team.query.get(int(current_user.get_id().split('_')[1]))
    if not team:
        return jsonify({'success': False, 'error': 'Team not found'}), 404

    game = team.game

    # Check if tracking is enabled or game is paused
    if not game.tab_penalty_enabled or game.pause_mode:
        return jsonify({
            'success': False,
            'tracking_disabled': True,
            'total_away_seconds': team.tab_away_seconds or 0
        })

    # Check if game has any open rounds
    open_rounds = Round.query.filter_by(game_id=game.id, is_open=True).first()
    if not open_rounds:
        return jsonify({
            'success': False,
            'game_finished': True,
            'total_away_seconds': team.tab_away_seconds or 0
        })

    # Add 1 second
    team.tab_away_seconds = (team.tab_away_seconds or 0) + 1
    db.session.commit()

    # Broadcast to all clients (player + admin)
    try:
        from app import socketio
        socketio.emit('tab_time_updated', {
            'team_id': team.id,
            'total_away_seconds': team.tab_away_seconds,
            'penalty_points': team.tab_penalty_points
        }, room=f'game_{game.id}')
        socketio.emit('tab_time_updated', {
            'team_id': team.id,
            'total_away_seconds': team.tab_away_seconds,
            'penalty_points': team.tab_penalty_points
        }, room=f'spreadsheet_{game.id}')
    except Exception as e:
        print(f'[API] Error broadcasting tab_time_updated: {e}')

    return jsonify({
        'success': True,
        'total_away_seconds': team.tab_away_seconds,
        'penalty_points': team.tab_penalty_points
    })


@bp.route('/team/report-tab-switch', methods=['POST'])
@team_required_api
def report_tab_switch():
    """Report a tab switch (called when player leaves the tab)."""
    team = Team.query.get(int(current_user.get_id().split('_')[1]))
    if not team:
        return jsonify({'success': False, 'error': 'Team not found'}), 404

    game = team.game

    # Check if tracking is enabled or game is paused
    if not game.tab_penalty_enabled or game.pause_mode:
        return jsonify({
            'success': False,
            'tracking_disabled': True,
            'tab_switch_count': team.tab_switch_count or 0
        })

    # Check if game has any open rounds
    open_rounds = Round.query.filter_by(game_id=game.id, is_open=True).first()
    if not open_rounds:
        return jsonify({
            'success': False,
            'game_finished': True,
            'tab_switch_count': team.tab_switch_count or 0
        })

    # Increment tab switch count
    team.tab_switch_count = (team.tab_switch_count or 0) + 1
    db.session.commit()

    # Broadcast to admin views
    try:
        from app import socketio
        socketio.emit('tab_switch_updated', {
            'team_id': team.id,
            'tab_switch_count': team.tab_switch_count
        }, room=f'game_{game.id}')
        socketio.emit('tab_switch_updated', {
            'team_id': team.id,
            'tab_switch_count': team.tab_switch_count
        }, room=f'spreadsheet_{game.id}')
    except Exception as e:
        print(f'[API] Error broadcasting tab_switch_updated: {e}')

    return jsonify({
        'success': True,
        'tab_switch_count': team.tab_switch_count
    })


@bp.route('/team/report-away-time', methods=['POST'])
@team_required_api
def report_away_time():
    """Report time spent away from the tab (for anti-cheat tracking)."""
    team = Team.query.get(int(current_user.get_id().split('_')[1]))
    if not team:
        return jsonify({'success': False, 'error': 'Team not found'}), 404

    game = team.game

    # Check if tab penalty tracking is enabled for this game
    if not game.tab_penalty_enabled:
        return jsonify({
            'success': True,
            'tracking_disabled': True,
            'total_away_seconds': team.tab_away_seconds or 0,
            'penalty_points': team.tab_penalty_points
        })

    # Check if game has any open rounds (don't track if all rounds closed)
    open_rounds = Round.query.filter_by(game_id=game.id, is_open=True).first()
    if not open_rounds:
        return jsonify({
            'success': True,
            'game_finished': True,
            'total_away_seconds': team.tab_away_seconds or 0,
            'penalty_points': team.tab_penalty_points
        })

    data = request.get_json()
    if not data:
        return jsonify({'success': False, 'error': 'No data provided'}), 400

    seconds = data.get('seconds', 0)
    if seconds > 0:
        team.tab_away_seconds = (team.tab_away_seconds or 0) + int(seconds)
        db.session.commit()

        # Emit Socket.IO event to update spreadsheet in real-time
        try:
            from app import socketio
            socketio.emit('tab_penalty_updated', {
                'team_id': team.id,
                'tab_away_seconds': team.tab_away_seconds,
                'penalty_points': team.tab_penalty_points
            }, room=f'spreadsheet_{team.game_id}')
        except Exception:
            pass

    return jsonify({
        'success': True,
        'total_away_seconds': team.tab_away_seconds,
        'penalty_points': team.tab_penalty_points
    })


@bp.route('/team/<int:team_id>/reset-tab-penalty', methods=['POST'])
@admin_required_api
def reset_tab_penalty(team_id):
    """Reset a team's tab away penalty (admin only)."""
    team = Team.query.get_or_404(team_id)

    team.tab_away_seconds = 0
    team.tab_switch_count = 0
    db.session.commit()

    # Emit Socket.IO events
    try:
        from app import socketio
        socketio.emit('tab_penalty_updated', {
            'team_id': team.id,
            'tab_away_seconds': 0,
            'penalty_points': 0
        }, room=f'spreadsheet_{team.game_id}')
        socketio.emit('tab_switch_updated', {
            'team_id': team.id,
            'tab_switch_count': 0
        }, room=f'game_{team.game_id}')
    except Exception:
        pass

    return jsonify({'success': True})


@bp.route('/team/<int:team_id>/tab-away-seconds', methods=['PUT'])
@admin_required_api
def set_tab_away_seconds(team_id):
    """Set a team's tab away seconds directly (admin only)."""
    team = Team.query.get_or_404(team_id)
    data = request.get_json()

    if not data or 'seconds' not in data:
        return jsonify({'success': False, 'error': 'Seconds value required'}), 400

    try:
        seconds = int(data['seconds'])
        if seconds < 0:
            seconds = 0
    except (ValueError, TypeError):
        return jsonify({'success': False, 'error': 'Invalid seconds value'}), 400

    team.tab_away_seconds = seconds
    db.session.commit()

    # Emit Socket.IO events
    try:
        from app import socketio
        print(f'[API] set_tab_away_seconds: Emitting to spreadsheet_{team.game_id} and game_{team.game_id}')
        # Notify spreadsheet
        socketio.emit('tab_penalty_updated', {
            'team_id': team.id,
            'tab_away_seconds': team.tab_away_seconds,
            'penalty_points': team.tab_penalty_points
        }, room=f'spreadsheet_{team.game_id}')

        # Notify players so they fetch fresh time (same pattern as reset button)
        game = Game.query.get(team.game_id)
        print(f'[API] set_tab_away_seconds: Emitting tab_penalty_tracking_changed to game_{team.game_id}')
        socketio.emit('tab_penalty_tracking_changed', {
            'enabled': game.tab_penalty_enabled if game else True
        }, room=f'game_{team.game_id}')
    except Exception as e:
        print(f'[API] set_tab_away_seconds: Error emitting socket events: {e}')

    return jsonify({
        'success': True,
        'tab_away_seconds': team.tab_away_seconds,
        'penalty_points': team.tab_penalty_points
    })


@bp.route('/team/<int:team_id>/manual-penalty', methods=['PUT'])
@admin_required_api
def set_manual_penalty(team_id):
    """Set a team's manual penalty points (admin only)."""
    team = Team.query.get_or_404(team_id)
    data = request.get_json()

    if not data or 'points' not in data:
        return jsonify({'success': False, 'error': 'Points value required'}), 400

    try:
        points = float(data['points'])
        if points < 0:
            points = 0
    except (ValueError, TypeError):
        return jsonify({'success': False, 'error': 'Invalid points value'}), 400

    team.manual_penalty_points = points
    db.session.commit()

    # Emit Socket.IO events
    try:
        from app import socketio
        socketio.emit('manual_penalty_updated', {
            'team_id': team.id,
            'manual_penalty_points': team.manual_penalty_points
        }, room=f'spreadsheet_{team.game_id}')
        socketio.emit('score_updated', {
            'team_id': team.id
        }, room=f'game_{team.game_id}')
    except Exception as e:
        print(f'[API] set_manual_penalty: Error emitting socket events: {e}')

    return jsonify({
        'success': True,
        'manual_penalty_points': team.manual_penalty_points
    })


@bp.route('/game/<int:game_id>/tab-penalty-enabled', methods=['PUT'])
@admin_required_api
def toggle_tab_penalty(game_id):
    """Toggle tab penalty tracking for a game (admin only)."""
    print(f'[API] toggle_tab_penalty called for game {game_id}')
    game = Game.query.get_or_404(game_id)
    data = request.get_json()
    print(f'[API] Request data: {data}')

    if data and 'enabled' in data:
        game.tab_penalty_enabled = bool(data['enabled'])
    else:
        # Toggle if no value provided
        game.tab_penalty_enabled = not game.tab_penalty_enabled

    db.session.commit()
    print(f'[API] tab_penalty_enabled set to: {game.tab_penalty_enabled}')

    # Emit Socket.IO event to notify players and other admin tabs
    try:
        from app import socketio
        print(f'[API] Emitting tab_penalty_tracking_changed to game_{game_id} and spreadsheet_{game_id}')
        # Notify players
        socketio.emit('tab_penalty_tracking_changed', {
            'enabled': game.tab_penalty_enabled
        }, room=f'game_{game_id}')
        # Notify admin spreadsheet views
        socketio.emit('tab_penalty_tracking_changed', {
            'enabled': game.tab_penalty_enabled
        }, room=f'spreadsheet_{game_id}')
    except Exception as e:
        print(f'[API] Error emitting socket event: {e}')

    return jsonify({
        'success': True,
        'tab_penalty_enabled': game.tab_penalty_enabled
    })


@bp.route('/game/<int:game_id>/reset-all-tab-penalties', methods=['POST'])
@admin_required_api
def reset_all_tab_penalties(game_id):
    """Reset all teams' tab penalties for a game (admin only)."""
    print(f'[API] reset_all_tab_penalties called for game {game_id}')
    game = Game.query.get_or_404(game_id)

    # Reset all teams' tab away seconds and switch counts
    teams = Team.query.filter_by(game_id=game_id).all()
    for team in teams:
        team.tab_away_seconds = 0
        team.tab_switch_count = 0

    db.session.commit()
    print(f'[API] Reset {len(teams)} teams to 0 seconds and 0 switches')

    # Emit Socket.IO events to ALL clients
    try:
        from app import socketio
        print(f'[API] Broadcasting reset to game_{game_id} and spreadsheet_{game_id}')

        # Notify players - use same event as Start/Pause so they fetch fresh time from DB
        socketio.emit('tab_penalty_tracking_changed', {
            'enabled': game.tab_penalty_enabled
        }, room=f'game_{game_id}')

        # Notify admin views - send update for each team
        for team in teams:
            socketio.emit('tab_penalty_updated', {
                'team_id': team.id,
                'tab_away_seconds': 0,
                'penalty_points': 0
            }, room=f'spreadsheet_{game_id}')
    except Exception as e:
        print(f'[API] Error broadcasting reset: {e}')

    return jsonify({
        'success': True,
        'teams_reset': len(teams)
    })


@bp.route('/game/<int:game_id>/name', methods=['PUT'])
@admin_required_api
def update_game_name(game_id):
    """Update game name (admin only)."""
    game = Game.query.get_or_404(game_id)
    data = request.get_json()

    if not data or 'name' not in data:
        return jsonify({'success': False, 'error': 'Name is required'}), 400

    new_name = data['name'].strip()
    if not new_name:
        return jsonify({'success': False, 'error': 'Name cannot be empty'}), 400

    game.name = new_name
    db.session.commit()

    return jsonify({
        'success': True,
        'name': game.name
    })


@bp.route('/game/<int:game_id>/pause', methods=['PUT'])
@admin_required_api
def set_game_pause(game_id):
    """Set game pause mode (admin only).

    pause_mode can be:
    - null/None: Game is playing normally
    - 'starting': Game starting soon (pre-game pause)
    - 'halftime': Half time break
    """
    game = Game.query.get_or_404(game_id)
    data = request.get_json()

    pause_mode = data.get('pause_mode') if data else None

    # Validate pause_mode
    if pause_mode is not None and pause_mode not in ['starting', 'halftime']:
        return jsonify({'success': False, 'error': 'Invalid pause mode'}), 400

    # When pausing, also pause tab penalty tracking
    # When resuming, restore tab penalty tracking
    was_paused = game.pause_mode is not None
    will_be_paused = pause_mode is not None

    game.pause_mode = pause_mode

    # Auto-pause tab penalty when game is paused, re-enable when resumed
    if will_be_paused and not was_paused:
        # Pause - disable tab penalty tracking
        game.tab_penalty_enabled = False
    elif not will_be_paused and was_paused:
        # Resume - re-enable tab penalty tracking
        game.tab_penalty_enabled = True

    db.session.commit()

    # Emit Socket.IO event to notify players
    try:
        from app import socketio
        socketio.emit('game_pause_changed', {
            'pause_mode': game.pause_mode,
            'tab_penalty_enabled': game.tab_penalty_enabled
        }, room=f'game_{game_id}')
        # Also notify admin views
        socketio.emit('game_pause_changed', {
            'pause_mode': game.pause_mode,
            'tab_penalty_enabled': game.tab_penalty_enabled
        }, room=f'spreadsheet_{game_id}')
    except Exception as e:
        print(f'[API] Error emitting game_pause_changed: {e}')

    return jsonify({
        'success': True,
        'pause_mode': game.pause_mode
    })


@bp.route('/game/<int:game_id>/regenerate-qr', methods=['POST'])
@admin_required_api
def regenerate_qr_code(game_id):
    """Regenerate QR code for a game with correct BASE_URL (admin only)."""
    from flask import current_app
    from utils import generate_qr_code

    game = Game.query.get_or_404(game_id)
    base_url = current_app.config.get('BASE_URL', 'http://localhost:5777')
    qr_path = generate_qr_code(game.code, game.id, base_url)
    game.qr_code_path = qr_path
    db.session.commit()

    return jsonify({
        'success': True,
        'qr_path': qr_path,
        'base_url': base_url
    })


@bp.route('/game/<int:game_id>/finish', methods=['POST'])
@admin_required_api
def finish_game(game_id):
    """Mark a game as finished, revealing final scores (admin only)."""
    game = Game.query.get_or_404(game_id)
    game.is_finished = True
    db.session.commit()

    # Emit Socket.IO event to notify all clients
    try:
        from app import socketio
        socketio.emit('game_finished', {
            'game_id': game_id
        }, room=f'game_{game_id}')
    except Exception:
        pass

    return jsonify({
        'success': True,
        'is_finished': game.is_finished
    })


@bp.route('/game/<int:game_id>/unfinish', methods=['POST'])
@admin_required_api
def unfinish_game(game_id):
    """Mark a game as not finished (admin only)."""
    game = Game.query.get_or_404(game_id)
    game.is_finished = False
    db.session.commit()

    # Emit Socket.IO event to notify all clients
    try:
        from app import socketio
        socketio.emit('game_unfinished', {
            'game_id': game_id
        }, room=f'game_{game_id}')
    except Exception:
        pass

    return jsonify({
        'success': True,
        'is_finished': game.is_finished
    })


@bp.route('/team/<int:team_id>/name', methods=['PUT'])
@admin_required_api
def admin_update_team_name(team_id):
    """Update a team's name (admin only)."""
    team = Team.query.get_or_404(team_id)
    data = request.get_json()

    if not data or 'name' not in data:
        return jsonify({'success': False, 'error': 'Name is required'}), 400

    new_name = data['name'].strip()
    if not new_name:
        return jsonify({'success': False, 'error': 'Name cannot be empty'}), 400

    # Check for duplicate within game
    existing = Team.query.filter_by(game_id=team.game_id, name=new_name).first()
    if existing and existing.id != team.id:
        return jsonify({'success': False, 'error': 'Team name already taken'}), 400

    team.name = new_name
    db.session.commit()

    # Emit Socket.IO event to both admin spreadsheet and player game rooms
    try:
        from app import socketio
        event_data = {
            'team_id': team.id,
            'name': team.name
        }
        socketio.emit('team_updated', event_data, room=f'spreadsheet_{team.game_id}')
        socketio.emit('team_updated', event_data, room=f'game_{team.game_id}')
    except Exception:
        pass

    return jsonify({'success': True, 'name': team.name})


@bp.route('/team/<int:team_id>', methods=['DELETE'])
@admin_required_api
def delete_team(team_id):
    """Delete a team and all its answers (admin only)."""
    team = Team.query.get_or_404(team_id)
    game_id = team.game_id
    team_name = team.name

    # Clean up related records that do not cascade from Team
    ResubmitPermission.query.filter_by(team_id=team_id).delete()
    ChatMessage.query.filter_by(team_id=team_id).delete()
    RoundBonus.query.filter_by(team_id=team_id).delete()

    # Media uploads: remove files from DO Spaces, then the DB rows
    uploads = MediaUpload.query.filter_by(team_id=team_id).all()
    for upload in uploads:
        if upload.storage_key:
            try:
                from storage import delete_from_spaces
                delete_from_spaces(upload.storage_key)
            except Exception as e:
                print(f'[API] Failed to delete Spaces file for upload {upload.id}: {e}')
        db.session.delete(upload)

    db.session.delete(team)
    db.session.commit()

    # Emit Socket.IO event
    try:
        from app import socketio
        socketio.emit('team_deleted', {
            'team_id': team_id
        }, room=f'spreadsheet_{game_id}')
    except Exception:
        pass

    return jsonify({'success': True, 'message': f'Team "{team_name}" deleted'})


@bp.route('/round/<int:round_id>/question/<question_id>/betting-results', methods=['POST'])
@admin_required_api
def set_betting_results(round_id, question_id):
    """Set betting results for a question and calculate scores.

    Expected JSON body:
    {
        "results": ["Horse 1", "Horse 3", "Horse 2"],  // Winners in order (1st, 2nd, 3rd)
        "multipliers": [3, 2, 1]  // Optional: override multipliers per place
    }
    """
    import json

    round_obj = Round.query.get_or_404(round_id)
    game = round_obj.game

    data = request.get_json()
    if not data or 'results' not in data:
        return jsonify({'success': False, 'error': 'Results required'}), 400

    results = data['results']  # List of winning choices in order

    # Get the question config
    questions = round_obj.get_questions()
    question = None
    for q in questions:
        if q.get('id') == question_id:
            question = q
            break

    if not question or question.get('type') != 'betting':
        return jsonify({'success': False, 'error': 'Question not found or not a betting question'}), 400

    betting_config = question.get('betting', {})

    # Update multipliers if provided
    if 'multipliers' in data:
        betting_config['multipliers'] = data['multipliers']
        question['betting'] = betting_config

    multipliers = betting_config.get('multipliers', [1])

    # Store the results in the question config
    question['betting_results'] = results
    round_obj.set_questions(questions)

    # Now update all answers for this question
    answers = Answer.query.filter_by(round_id=round_id, question_id=question_id).all()
    updated_count = 0

    for answer in answers:
        try:
            bet_data = json.loads(answer.answer_text)
            bet_amount = bet_data.get('bet_amount', 0)
            choice = bet_data.get('choice', '')

            # Calculate points: (bet * multiplier) - bet
            # 1st (x2): 3*2-3=3, 2nd (x1): 3*1-3=0, loser (x0): 3*0-3=-3
            if choice in results:
                place = results.index(choice)
                multiplier = multipliers[place] if place < len(multipliers) else 0
            else:
                multiplier = 0
            points = (bet_amount * multiplier) - bet_amount

            answer.points = points
            updated_count += 1
        except (json.JSONDecodeError, KeyError, TypeError):
            # Invalid betting data, leave as-is
            pass

    db.session.commit()

    # Emit Socket.IO event
    try:
        from app import socketio
        socketio.emit('betting_results_set', {
            'round_id': round_id,
            'question_id': question_id,
            'results': results
        }, room=f'spreadsheet_{game.id}')
        socketio.emit('score_updated', {
            'round_id': round_id
        }, room=f'spreadsheet_{game.id}')

        # Also emit to game room for players viewing their answers
        # Re-fetch answers to get updated points
        updated_answers = Answer.query.filter_by(round_id=round_id, question_id=question_id).all()
        for answer in updated_answers:
            socketio.emit('answer_score_updated', {
                'round_id': round_id,
                'question_id': question_id,
                'team_id': answer.team_id,
                'points': answer.points
            }, room=f'game_{game.id}')
    except Exception:
        pass

    return jsonify({
        'success': True,
        'updated_count': updated_count,
        'results': results
    })


@bp.route('/round/<int:round_id>/question/<question_id>/betting-results', methods=['GET'])
@admin_required_api
def get_betting_results(round_id, question_id):
    """Get betting results for a question."""
    round_obj = Round.query.get_or_404(round_id)

    questions = round_obj.get_questions()
    for q in questions:
        if q.get('id') == question_id:
            if q.get('type') != 'betting':
                return jsonify({'success': False, 'error': 'Not a betting question'}), 400

            return jsonify({
                'success': True,
                'results': q.get('betting_results', []),
                'choices': q.get('betting', {}).get('choices', []),
                'multipliers': q.get('betting', {}).get('multipliers', [1]),
                'num_places': q.get('betting', {}).get('num_places', 1)
            })

    return jsonify({'success': False, 'error': 'Question not found'}), 404


@bp.route('/round/<int:round_id>/betting-questions', methods=['GET'])
@admin_required_api
def get_betting_questions(round_id):
    """Get all betting questions in a round with their configs and results."""
    round_obj = Round.query.get_or_404(round_id)
    questions = round_obj.get_questions()

    betting_questions = []
    for q in questions:
        if q.get('type') == 'betting':
            betting_config = q.get('betting', {})
            betting_questions.append({
                'id': q.get('id'),
                'text': q.get('text', ''),
                'choices': betting_config.get('choices', []),
                'num_places': betting_config.get('num_places', 1),
                'multipliers': betting_config.get('multipliers', [1]),
                'max_bet': betting_config.get('max_bet', 3),
                'results': q.get('betting_results', [])
            })

    return jsonify({
        'success': True,
        'betting_questions': betting_questions
    })


@bp.route('/game/<int:game_id>/active-timers', methods=['GET'])
def get_active_timers(game_id):
    """Get active timers for a game (public endpoint for players)."""
    import time

    timers = []
    current_time = time.time()

    # Get all rounds for this game with active timers
    rounds_with_timers = Round.query.filter(
        Round.game_id == game_id,
        Round.timer_end_time.isnot(None)
    ).all()

    for round_obj in rounds_with_timers:
        remaining = int(round_obj.timer_end_time - current_time)
        if remaining > 0:
            timers.append({
                'round_id': round_obj.id,
                'seconds_remaining': remaining
            })
        else:
            # Timer expired, clean it up
            round_obj.timer_end_time = None

    # Commit any cleared timers
    if rounds_with_timers:
        db.session.commit()

    print(f'[API] get_active_timers for game_id={game_id}: {timers}')
    return jsonify({
        'success': True,
        'timers': timers
    })


@bp.route('/beta-request', methods=['POST', 'OPTIONS'])
def submit_beta_request():
    """Submit a beta access request (public endpoint, CORS enabled for fatbigquiz.com)."""
    # Handle CORS preflight
    allowed_origins = [
        'https://fatbigquiz.com',
        'https://www.fatbigquiz.com',
        'http://localhost:3000',
    ]
    origin = request.headers.get('Origin', '')
    cors_origin = origin if origin in allowed_origins else allowed_origins[0]

    if request.method == 'OPTIONS':
        response = jsonify({'ok': True})
        response.headers['Access-Control-Allow-Origin'] = cors_origin
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type'
        return response

    data = request.get_json()
    if not data:
        print('[API] Beta request: No data provided')
        resp = jsonify({'success': False, 'error': 'No data provided'})
        resp.headers['Access-Control-Allow-Origin'] = cors_origin
        return resp, 400

    name = (data.get('name') or '').strip()
    email = (data.get('email') or '').strip().lower()
    source = (data.get('source') or 'quiz-app').strip()

    if not name or not email:
        print(f'[API] Beta request: Missing fields - name={name}, email={email}')
        resp = jsonify({'success': False, 'error': 'Name and email are required'})
        resp.headers['Access-Control-Allow-Origin'] = cors_origin
        return resp, 400

    # Basic email validation
    if '@' not in email or '.' not in email.split('@')[-1]:
        print(f'[API] Beta request: Invalid email - {email}')
        resp = jsonify({'success': False, 'error': 'Please enter a valid email address'})
        resp.headers['Access-Control-Allow-Origin'] = cors_origin
        return resp, 400

    # Check for duplicate
    existing = BetaRequest.query.filter_by(email=email).first()
    if existing:
        print(f'[API] Beta request: Duplicate email - {email}')
        resp = jsonify({'success': True, 'message': 'You are already on the list!'})
        resp.headers['Access-Control-Allow-Origin'] = cors_origin
        return resp

    try:
        beta_req = BetaRequest(name=name, email=email, source=source)
        db.session.add(beta_req)
        db.session.commit()
        print(f'[API] Beta request: Success - {name} ({email}) [source={source}]')

        # Send admin notification email
        try:
            send_admin_list_notification(email=email, name=name, source=source)
        except Exception as notify_err:
            db_log('error', 'api', f'Beta request notification failed: {notify_err}', {'email': email})
            print(f'[API] Beta request: Admin notification failed - {notify_err}')

        resp = jsonify({'success': True, 'message': 'Thanks! We will be in touch soon.'})
        resp.headers['Access-Control-Allow-Origin'] = cors_origin
        return resp
    except Exception as e:
        db.session.rollback()
        db_log('error', 'api', f'Beta request failed: {e}', {'email': email, 'name': name})
        print(f'[API] Beta request: Error - {e}')
        resp = jsonify({'success': False, 'error': 'Something went wrong. Please try again.'})
        resp.headers['Access-Control-Allow-Origin'] = cors_origin
        return resp, 500


# ===== Product Embed for Ecosystem Ads =====

EMBED_CORS_ORIGINS = [
    'https://laurence.computer',
    'https://aiblogbuilder.laurence.computer',
    'https://promptnews.laurence.computer',
    'https://crowdsauced.laurence.computer',
    'https://www.mariopintomma.com',
    'https://fatbigquiz.com',
    'https://coffeegoblin.co.uk',
    'http://localhost:3000',
    'http://localhost:5001',
]


@bp.route('/products/embed', methods=['GET', 'OPTIONS'])
def products_embed():
    """Public endpoint for cross-site product ads.
    Returns the Fat Big Quiz App as an embeddable product card."""
    origin = request.headers.get('Origin', '')
    cors_origin = origin if origin in EMBED_CORS_ORIGINS else EMBED_CORS_ORIGINS[0]

    if request.method == 'OPTIONS':
        resp = jsonify({})
        resp.headers['Access-Control-Allow-Origin'] = cors_origin
        resp.headers['Access-Control-Allow-Methods'] = 'GET, OPTIONS'
        resp.headers['Access-Control-Allow-Headers'] = 'Content-Type'
        return resp

    products = [
        {
            'id': 'quiz-app',
            'name': 'Fat Big Quiz App',
            'description': 'Host your own pub quiz. Create rounds, manage teams, live scoring, and instant results.',
            'price_display': 'Free',
            'image_url': 'https://fatbigquiz.com/logo.png',
            'product_url': 'https://app.fatbigquiz.com',
            'limited_edition': False,
            'is_preorder': False,
            'category': 'Quiz App',
            'shop_name': 'Fat Big Quiz',
        },
    ]

    import random
    random.shuffle(products)
    limit = min(request.args.get('limit', 6, type=int), 20)
    products = products[:limit]

    resp = jsonify({'success': True, 'count': len(products), 'products': products})
    resp.headers['Access-Control-Allow-Origin'] = cors_origin
    return resp


# =============================================================================
# RECENT SALES (for laurence.computer live ticker)
# =============================================================================

@bp.route('/recent-sales', methods=['GET'])
def recent_sales():
    """
    Return recent successful payments for the live ticker.

    Protected by X-Ticker-Key header. Returns the 5 most recent
    checkout_completed events as sales entries.
    """
    ticker_key = os.environ.get('TICKER_API_KEY', '')
    provided_key = request.headers.get('X-Ticker-Key', '')

    if not ticker_key or provided_key != ticker_key:
        return jsonify({'error': 'Unauthorised'}), 401

    # Test emails to exclude
    test_emails = {'laurencestephan@hotmail.com', 'laurencedotcomputer@gmail.com'}

    # Get recent successful payments (checkout_completed and invoice_paid)
    events = PaymentEvent.query.filter(
        PaymentEvent.event_type.in_(['checkout_completed', 'invoice_paid'])
    ).order_by(PaymentEvent.created_at.desc()).limit(20).all()

    sales = []
    for event in events:
        # Skip test emails
        if event.admin_id:
            admin = Admin.query.get(event.admin_id)
            if admin and admin.email and admin.email.lower() in test_emails:
                continue

        # Build title from plan type
        plan = event.plan_type or 'unknown'
        if plan == 'event':
            metadata = {}
            if event.metadata_json:
                try:
                    metadata = json.loads(event.metadata_json)
                except (json.JSONDecodeError, TypeError):
                    pass
            max_teams = metadata.get('max_teams', '')
            title = f'Fat Big Quiz - Event Pack ({max_teams} teams)' if max_teams else 'Fat Big Quiz - Event Pack'
            sale_type = 'purchase'
        elif plan == 'pro_monthly':
            title = 'Fat Big Quiz - Pro Monthly'
            sale_type = 'subscription'
        elif plan == 'pro_yearly':
            title = 'Fat Big Quiz - Pro Yearly'
            sale_type = 'subscription'
        else:
            title = 'Fat Big Quiz - Purchase'
            sale_type = 'purchase'

        sales.append({
            'title': title,
            'url': 'https://app.fatbigquiz.com',
            'date': event.created_at.strftime('%Y-%m-%d') if event.created_at else None,
            'type': sale_type,
        })

        if len(sales) >= 5:
            break

    return jsonify({'sales': sales})


@bp.route('/sales-summary', methods=['GET'])
def sales_summary():
    """
    Return total revenue and order stats for the laurence.computer leaderboard.

    Protected by X-Ticker-Key header. Filters out test emails.
    """
    ticker_key = os.environ.get('TICKER_API_KEY', '')
    provided_key = request.headers.get('X-Ticker-Key', '')

    if not ticker_key or provided_key != ticker_key:
        return jsonify({'error': 'Unauthorised'}), 401

    # Test emails to exclude
    test_emails = {'laurencestephan@hotmail.com', 'laurencedotcomputer@gmail.com'}

    # Get all completed payment events
    events = PaymentEvent.query.filter(
        PaymentEvent.event_type.in_(['checkout_completed', 'invoice_paid'])
    ).order_by(PaymentEvent.created_at.asc()).all()

    total_revenue = 0
    total_orders = 0
    first_sale_date = None

    for event in events:
        # Filter out test emails
        if event.admin_id:
            admin = Admin.query.get(event.admin_id)
            if admin and admin.email and admin.email.lower() in test_emails:
                continue

        total_orders += 1
        total_revenue += event.amount or 0

        if first_sale_date is None and event.created_at:
            first_sale_date = event.created_at.strftime('%Y-%m-%d')

    return jsonify({
        'brand': 'Fat Big Quiz',
        'total_revenue_pence': total_revenue,
        'total_orders': total_orders,
        'first_sale_date': first_sale_date,
        'currency': 'GBP',
    })


# =============================================================================
# GAME TIMER
# =============================================================================

@bp.route('/game/<int:game_id>/timer', methods=['PUT'])
@admin_required_api
def set_game_timer(game_id):
    """Start or stop the game-level timer."""
    game = Game.query.get_or_404(game_id)
    data = request.get_json()
    action = data.get('action', 'start')
    seconds = data.get('seconds', 3600)

    if action == 'start':
        import time
        game.timer_end_time = time.time() + seconds
        db.session.commit()

        try:
            from app import socketio
            socketio.emit('game_timer_started', {
                'game_id': game_id,
                'seconds': seconds,
                'end_time': game.timer_end_time,
            }, room=f'game_{game_id}')
        except Exception:
            pass

        print(f'[API] Game timer started: game={game_id}, seconds={seconds}')
        return jsonify({'success': True, 'end_time': game.timer_end_time})

    elif action == 'stop':
        game.timer_end_time = None
        db.session.commit()

        try:
            from app import socketio
            socketio.emit('game_timer_stopped', {
                'game_id': game_id,
            }, room=f'game_{game_id}')
        except Exception:
            pass

        print(f'[API] Game timer stopped: game={game_id}')
        return jsonify({'success': True})

    return jsonify({'success': False, 'error': 'Invalid action'}), 400


@bp.route('/game/<int:game_id>/timer/expire', methods=['POST'])
@admin_required_api
def expire_game_timer(game_id):
    """Called when game timer expires - close all rounds."""
    game = Game.query.get_or_404(game_id)
    game.timer_end_time = None

    # Close all open rounds
    rounds = Round.query.filter_by(game_id=game_id, is_open=True).all()
    for round_obj in rounds:
        round_obj.is_open = False
        round_obj.timer_end_time = None

    db.session.commit()

    try:
        from app import socketio
        for round_obj in rounds:
            socketio.emit('round_closed', {'round_id': round_obj.id}, room=f'game_{game_id}')
        socketio.emit('game_timer_expired', {'game_id': game_id}, room=f'game_{game_id}')
    except Exception:
        pass

    print(f'[API] Game timer expired: game={game_id}, closed {len(rounds)} rounds')
    return jsonify({'success': True, 'rounds_closed': len(rounds)})


# =============================================================================
# GAME SETTINGS (type, round label, gallery)
# =============================================================================

@bp.route('/game/<int:game_id>/settings', methods=['PUT'])
@admin_required_api
def update_game_settings(game_id):
    """Update game settings (type, round label, gallery visibility)."""
    game = Game.query.get_or_404(game_id)
    data = request.get_json()

    if 'game_type' in data:
        game.game_type = data['game_type']
    if 'round_label' in data:
        game.round_label = data['round_label']
    if 'is_gallery_public' in data:
        game.is_gallery_public = data['is_gallery_public']

    db.session.commit()
    print(f'[API] Game settings updated: game={game_id}')
    return jsonify({'success': True})


# =============================================================================
# ROUND SUBMISSION MODE + BONUS THRESHOLDS + BRANCHING
# =============================================================================

@bp.route('/round/<int:round_id>/settings', methods=['PUT'])
@admin_required_api
def update_round_settings(round_id):
    """Update round settings (submission mode, bonus thresholds, branching)."""
    round_obj = Round.query.get_or_404(round_id)
    data = request.get_json()

    if 'submission_mode' in data:
        if data['submission_mode'] in ('all_at_once', 'one_by_one'):
            round_obj.submission_mode = data['submission_mode']

    if 'bonus_thresholds' in data:
        round_obj.set_bonus_thresholds(data['bonus_thresholds'])

    if 'branching_rules' in data:
        round_obj.set_branching_rules(data['branching_rules'])

    db.session.commit()
    print(f'[API] Round settings updated: round={round_id}')
    return jsonify({'success': True})


# =============================================================================
# ONE-BY-ONE QUESTION SUBMISSION
# =============================================================================

@bp.route('/round/<int:round_id>/submit-question', methods=['POST'])
def submit_single_question(round_id):
    """Submit a single question answer (one-by-one mode)."""
    if not current_user.is_authenticated or not current_user.get_id().startswith('team_'):
        return jsonify({'success': False, 'error': 'Not authenticated as team'}), 401

    round_obj = Round.query.get_or_404(round_id)
    game = round_obj.game
    team_id = int(current_user.get_id().split('_')[1])
    team = Team.query.get(team_id)

    if not team or team.game_id != game.id:
        return jsonify({'success': False, 'error': 'Team not in this game'}), 403

    if not round_obj.is_open:
        return jsonify({'success': False, 'error': 'Round is closed'}), 400

    data = request.get_json()
    question_id = data.get('question_id')
    answer_text = data.get('answer_text', '').strip()

    if not question_id:
        return jsonify({'success': False, 'error': 'Missing question_id'}), 400

    # Find question config
    questions = round_obj.get_questions()
    question_config = None
    for q in questions:
        if q.get('id') == question_id:
            question_config = q
            break

    if not question_config:
        return jsonify({'success': False, 'error': 'Question not found'}), 404

    # Calculate points
    from utils import calculate_points_for_answer
    points = calculate_points_for_answer(question_config, answer_text)

    # Check for existing answer
    existing = Answer.query.filter_by(
        team_id=team_id, round_id=round_id, question_id=question_id
    ).first()

    if existing:
        # Check if resubmit allowed (rejected_resubmit on media, or admin permission)
        resubmit_perm = ResubmitPermission.query.filter_by(
            team_id=team_id, round_id=round_id
        ).first()
        if not resubmit_perm:
            return jsonify({'success': False, 'error': 'Already submitted'}), 400
        existing.answer_text = answer_text
        existing.points = points
        existing.submitted_at = datetime.utcnow()
    else:
        answer = Answer(
            team_id=team_id,
            round_id=round_id,
            question_id=question_id,
            answer_text=answer_text,
            points=points,
        )
        db.session.add(answer)

    db.session.commit()

    # Calculate and update round bonus
    bonus_points = _calculate_round_bonus(team_id, round_id)

    # Emit socket events
    try:
        from app import socketio
        socketio.emit('question_submitted', {
            'team_id': team_id,
            'round_id': round_id,
            'question_id': question_id,
            'points': points,
        }, room=f'game_{game.id}')

        socketio.emit('submission_update', {
            'team_id': team_id,
            'team_name': team.name,
            'round_id': round_id,
            'question_id': question_id,
            'answer_text': answer_text,
            'points': points,
        }, room=f'spreadsheet_{game.id}')
    except Exception:
        pass

    return jsonify({
        'success': True,
        'points': points,
        'bonus_points': bonus_points,
    })


# =============================================================================
# ROUND BONUS CALCULATION
# =============================================================================

def _calculate_round_bonus(team_id, round_id):
    """
    Calculate and store bonus points for a team in a round.

    Returns the current bonus points value.
    """
    round_obj = Round.query.get(round_id)
    if not round_obj:
        return 0

    thresholds = round_obj.get_bonus_thresholds()
    if not thresholds:
        return 0

    # Count correct answers (points > 0)
    correct_count = Answer.query.filter(
        Answer.team_id == team_id,
        Answer.round_id == round_id,
        Answer.points > 0,
    ).count()

    # Also count completed media uploads for this round
    completed_uploads = MediaUpload.query.filter(
        MediaUpload.team_id == team_id,
        MediaUpload.round_id == round_id,
        MediaUpload.upload_status == 'complete',
        MediaUpload.audit_status != 'rejected_final',
    ).count()

    total_correct = correct_count + completed_uploads

    # Find highest applicable threshold
    bonus_points = 0
    for threshold in sorted(thresholds, key=lambda t: t.get('correct_count', 0)):
        if total_correct >= threshold.get('correct_count', 0):
            bonus_points = threshold.get('bonus_points', 0)

    # Update or create RoundBonus record
    round_bonus = RoundBonus.query.filter_by(team_id=team_id, round_id=round_id).first()
    if round_bonus:
        round_bonus.bonus_points = bonus_points
        round_bonus.correct_count = total_correct
    else:
        round_bonus = RoundBonus(
            team_id=team_id,
            round_id=round_id,
            bonus_points=bonus_points,
            correct_count=total_correct,
        )
        db.session.add(round_bonus)

    db.session.commit()
    return bonus_points


@bp.route('/round/<int:round_id>/bonus-thresholds', methods=['GET'])
@admin_required_api
def get_bonus_thresholds(round_id):
    """Get bonus thresholds for a round."""
    round_obj = Round.query.get_or_404(round_id)
    return jsonify({
        'success': True,
        'thresholds': round_obj.get_bonus_thresholds(),
    })


@bp.route('/round/<int:round_id>/bonus-thresholds', methods=['PUT'])
@admin_required_api
def set_bonus_thresholds(round_id):
    """Set bonus thresholds for a round."""
    round_obj = Round.query.get_or_404(round_id)
    data = request.get_json()
    thresholds = data.get('thresholds', [])
    round_obj.set_bonus_thresholds(thresholds)
    db.session.commit()
    return jsonify({'success': True})


# =============================================================================
# BRANCHING RULES
# =============================================================================

@bp.route('/round/<int:round_id>/branching-rules', methods=['GET'])
@admin_required_api
def get_branching_rules(round_id):
    """Get branching rules for a round."""
    round_obj = Round.query.get_or_404(round_id)
    return jsonify({
        'success': True,
        'rules': round_obj.get_branching_rules(),
    })


@bp.route('/round/<int:round_id>/branching-rules', methods=['PUT'])
@admin_required_api
def set_branching_rules(round_id):
    """Set branching rules for a round."""
    round_obj = Round.query.get_or_404(round_id)
    data = request.get_json()
    rules = data.get('rules', [])
    round_obj.set_branching_rules(rules)
    db.session.commit()
    return jsonify({'success': True})


# =============================================================================
# MEDIA UPLOAD (Photo/Video)
# =============================================================================

MEDIA_ALLOWED_EXTENSIONS = {
    'jpg', 'jpeg', 'png', 'gif', 'webp', 'heic', 'heif',
    'mp4', 'mov', 'avi', 'webm', '3gp', 'mkv', 'm4v',
}

MEDIA_IMAGE_EXTENSIONS = {'jpg', 'jpeg', 'png', 'gif', 'webp', 'heic', 'heif'}
MEDIA_VIDEO_EXTENSIONS = {'mp4', 'mov', 'avi', 'webm', '3gp', 'mkv', 'm4v'}


@bp.route('/round/<int:round_id>/question/<question_id>/upload', methods=['POST'])
def upload_media(round_id, question_id):
    """
    Upload a photo or video for a task question.

    Creates a MediaUpload record and queues background processing.
    Points are auto-awarded on successful upload.
    """
    if not current_user.is_authenticated or not current_user.get_id().startswith('team_'):
        return jsonify({'success': False, 'error': 'Not authenticated as team'}), 401

    round_obj = Round.query.get_or_404(round_id)
    game = round_obj.game
    team_id = int(current_user.get_id().split('_')[1])
    team = Team.query.get(team_id)

    if not team or team.game_id != game.id:
        return jsonify({'success': False, 'error': 'Team not in this game'}), 403

    if not round_obj.is_open:
        return jsonify({'success': False, 'error': 'Round is closed'}), 400

    # Check for existing upload that's rejected_resubmit (allow re-upload)
    existing_upload = MediaUpload.query.filter_by(
        team_id=team_id, round_id=round_id, question_id=question_id,
    ).first()

    if existing_upload:
        if existing_upload.audit_status == 'rejected_final':
            return jsonify({'success': False, 'error': 'Submission permanently rejected'}), 400
        if existing_upload.upload_status == 'complete' and existing_upload.audit_status != 'rejected_resubmit':
            return jsonify({'success': False, 'error': 'Already uploaded. Awaiting audit.'}), 400

    # Get the file
    if 'file' not in request.files:
        return jsonify({'success': False, 'error': 'No file provided'}), 400

    file = request.files['file']
    if not file.filename:
        return jsonify({'success': False, 'error': 'Empty filename'}), 400

    # Check extension
    ext = file.filename.rsplit('.', 1)[-1].lower() if '.' in file.filename else ''
    if ext not in MEDIA_ALLOWED_EXTENSIONS:
        return jsonify({'success': False, 'error': f'File type .{ext} not supported'}), 400

    # Determine file type
    file_type = 'image' if ext in MEDIA_IMAGE_EXTENSIONS else 'video'

    # Check file size
    max_size = current_app.config.get('MAX_UPLOAD_SIZE_MB', 100) * 1024 * 1024
    file.seek(0, 2)
    file_size = file.tell()
    file.seek(0)
    if file_size > max_size:
        return jsonify({'success': False, 'error': f'File too large. Maximum {current_app.config.get("MAX_UPLOAD_SIZE_MB", 100)}MB.'}), 400

    # Save to temp file
    import tempfile
    temp_dir = tempfile.mkdtemp(prefix='fbq_upload_')
    temp_path = os.path.join(temp_dir, secure_filename(file.filename))
    file.save(temp_path)

    # Create or update MediaUpload record
    if existing_upload and existing_upload.audit_status == 'rejected_resubmit':
        # Re-upload after rejection
        upload = existing_upload
        upload.original_filename = file.filename
        upload.file_type = file_type
        upload.mime_type = file.content_type
        upload.file_size_bytes = file_size
        upload.upload_status = 'queued'
        upload.upload_progress = 0
        upload.error_message = None
        upload.audit_status = 'unaudited'
        upload.audit_notes = None
        upload.audited_at = None
    else:
        upload = MediaUpload(
            team_id=team_id,
            round_id=round_id,
            question_id=question_id,
            game_id=game.id,
            original_filename=file.filename,
            file_type=file_type,
            mime_type=file.content_type,
            file_size_bytes=file_size,
            upload_status='queued',
        )
        db.session.add(upload)

    db.session.commit()

    # Auto-award points
    questions = round_obj.get_questions()
    points = 0
    for q in questions:
        if q.get('id') == question_id:
            points = q.get('points', 1)
            break

    # Create/update answer record with points
    answer = Answer.query.filter_by(
        team_id=team_id, round_id=round_id, question_id=question_id
    ).first()
    if answer:
        answer.points = points
        answer.answer_text = f'[media:{upload.id}]'
        answer.submitted_at = datetime.utcnow()
    else:
        answer = Answer(
            team_id=team_id,
            round_id=round_id,
            question_id=question_id,
            answer_text=f'[media:{upload.id}]',
            points=points,
        )
        db.session.add(answer)
    db.session.commit()

    # Calculate round bonus
    _calculate_round_bonus(team_id, round_id)

    # Queue background processing
    from upload_worker import enqueue_upload
    enqueue_upload(upload.id, temp_path, current_app._get_current_object())

    print(f'[API] Media upload queued: upload={upload.id}, team={team_id}, type={file_type}')
    return jsonify({
        'success': True,
        'upload_id': upload.id,
        'status': 'queued',
        'points_awarded': points,
    })


@bp.route('/upload/<int:upload_id>/delete', methods=['POST'])
def delete_upload(upload_id):
    """Delete a media upload so the team can re-upload."""
    if not current_user.is_authenticated:
        return jsonify({'success': False, 'error': 'Not authenticated'}), 401

    upload = MediaUpload.query.get_or_404(upload_id)

    # Only the owning team can delete
    if not current_user.get_id().startswith('team_'):
        return jsonify({'success': False, 'error': 'Access denied'}), 403
    team_id = int(current_user.get_id().split('_')[1])
    if upload.team_id != team_id:
        return jsonify({'success': False, 'error': 'Access denied'}), 403

    # Cannot delete permanently rejected uploads
    if upload.audit_status == 'rejected_final':
        return jsonify({'success': False, 'error': 'Cannot delete permanently rejected submission'}), 400

    try:
        # Delete the DO Spaces file if it exists
        if upload.storage_url:
            try:
                from storage import delete_from_spaces
                delete_from_spaces(upload.storage_key)
            except Exception as e:
                db_log('warning', 'api', f'Failed to delete file from Spaces: {e}', {'upload_id': upload_id})

        # Remove the answer record
        answer = Answer.query.filter_by(
            team_id=team_id, round_id=upload.round_id, question_id=upload.question_id
        ).first()
        if answer:
            db.session.delete(answer)

        # Delete the upload record
        db.session.delete(upload)
        db.session.commit()

        print(f'[API] Media upload deleted: upload={upload_id}, team={team_id}')
        return jsonify({'success': True})
    except Exception as e:
        db.session.rollback()
        db_log('error', 'api', f'Failed to delete upload: {e}', {'upload_id': upload_id})
        return jsonify({'success': False, 'error': 'Failed to delete upload'}), 500


@bp.route('/upload/<int:upload_id>/status', methods=['GET'])
def get_upload_status(upload_id):
    """Get the current status of a media upload (polling endpoint)."""
    if not current_user.is_authenticated:
        return jsonify({'success': False, 'error': 'Not authenticated'}), 401

    upload = MediaUpload.query.get_or_404(upload_id)

    # Verify access (team owns it or admin)
    if current_user.get_id().startswith('team_'):
        team_id = int(current_user.get_id().split('_')[1])
        if upload.team_id != team_id:
            return jsonify({'success': False, 'error': 'Access denied'}), 403

    return jsonify({
        'success': True,
        'upload_id': upload.id,
        'status': upload.upload_status,
        'progress': upload.upload_progress,
        'error': upload.error_message,
        'url': upload.storage_url,
        'audit_status': upload.audit_status,
        'audit_notes': upload.audit_notes,
    })


@bp.route('/game/<int:game_id>/uploads', methods=['GET'])
@admin_required_api
def get_game_uploads(game_id):
    """Get all media uploads for a game (admin view)."""
    game = Game.query.get_or_404(game_id)
    uploads = MediaUpload.query.filter_by(game_id=game_id).order_by(MediaUpload.created_at.desc()).all()

    return jsonify({
        'success': True,
        'uploads': [{
            'id': u.id,
            'team_id': u.team_id,
            'team_name': u.team.name,
            'round_id': u.round_id,
            'question_id': u.question_id,
            'file_type': u.file_type,
            'upload_status': u.upload_status,
            'audit_status': u.audit_status,
            'audit_notes': u.audit_notes,
            'storage_url': u.storage_url,
            'created_at': u.created_at.isoformat() if u.created_at else None,
        } for u in uploads],
    })


@bp.route('/team/uploads', methods=['GET'])
def get_team_uploads():
    """Get current team's uploads."""
    if not current_user.is_authenticated or not current_user.get_id().startswith('team_'):
        return jsonify({'success': False, 'error': 'Not authenticated as team'}), 401

    team_id = int(current_user.get_id().split('_')[1])
    uploads = MediaUpload.query.filter_by(team_id=team_id).order_by(MediaUpload.created_at.desc()).all()

    return jsonify({
        'success': True,
        'uploads': [{
            'id': u.id,
            'round_id': u.round_id,
            'question_id': u.question_id,
            'file_type': u.file_type,
            'upload_status': u.upload_status,
            'upload_progress': u.upload_progress,
            'error_message': u.error_message,
            'audit_status': u.audit_status,
            'audit_notes': u.audit_notes,
            'storage_url': u.storage_url,
            'created_at': u.created_at.isoformat() if u.created_at else None,
        } for u in uploads],
    })


# =============================================================================
# AUDIT SYSTEM
# =============================================================================

@bp.route('/game/<int:game_id>/audit-queue', methods=['GET'])
@admin_required_api
def get_audit_queue(game_id):
    """Get unaudited media uploads for a game (Tinder-style queue)."""
    game = Game.query.get_or_404(game_id)
    uploads = MediaUpload.query.filter_by(
        game_id=game_id,
        upload_status='complete',
        audit_status='unaudited',
    ).order_by(MediaUpload.created_at.asc()).all()

    return jsonify({
        'success': True,
        'count': len(uploads),
        'uploads': [{
            'id': u.id,
            'team_id': u.team_id,
            'team_name': u.team.name,
            'round_id': u.round_id,
            'round_name': u.round.name,
            'question_id': u.question_id,
            'file_type': u.file_type,
            'storage_url': u.storage_url,
            'created_at': u.created_at.isoformat() if u.created_at else None,
        } for u in uploads],
    })


@bp.route('/upload/<int:upload_id>/audit', methods=['POST'])
@admin_required_api
def audit_upload(upload_id):
    """
    Audit a media upload (accept/reject).

    Actions:
    - accept: marks as accepted, points stay
    - reject_resubmit: marks as rejected, points removed, resubmission allowed
    - reject_final: marks as permanently rejected, points removed
    """
    upload = MediaUpload.query.get_or_404(upload_id)
    data = request.get_json()
    action = data.get('action')
    notes = data.get('notes', '')

    if action not in ('accept', 'reject_resubmit', 'reject_final'):
        return jsonify({'success': False, 'error': 'Invalid action'}), 400

    # Get admin ID from SSO user or Flask-Login session
    if hasattr(g, 'auth_user') and g.auth_user:
        email = g.auth_user.get('email', '').lower()
        admin_obj = Admin.query.filter_by(email=email).first()
        admin_id = admin_obj.id if admin_obj else None
    elif current_user.is_authenticated and current_user.get_id().startswith('admin_'):
        admin_id = int(current_user.get_id().split('_')[1])
    else:
        admin_id = None

    if action == 'accept':
        upload.audit_status = 'accepted'
    elif action == 'reject_resubmit':
        upload.audit_status = 'rejected_resubmit'
    elif action == 'reject_final':
        upload.audit_status = 'rejected_final'

    upload.audit_notes = notes
    upload.audited_at = datetime.utcnow()
    upload.audited_by = admin_id

    # Handle points for rejections
    if action in ('reject_resubmit', 'reject_final'):
        # Remove points from the answer
        answer = Answer.query.filter_by(
            team_id=upload.team_id,
            round_id=upload.round_id,
            question_id=upload.question_id,
        ).first()
        if answer:
            answer.points = 0

    db.session.commit()

    # Recalculate round bonus after audit change
    _calculate_round_bonus(upload.team_id, upload.round_id)

    # Emit socket event to notify team
    try:
        from app import socketio
        socketio.emit('audit_result', {
            'upload_id': upload.id,
            'question_id': upload.question_id,
            'round_id': upload.round_id,
            'audit_status': upload.audit_status,
            'audit_notes': notes,
            'can_resubmit': upload.can_resubmit,
        }, room=f'game_{upload.game_id}')
    except Exception:
        pass

    print(f'[API] Audit: upload={upload_id}, action={action}')
    return jsonify({'success': True, 'audit_status': upload.audit_status})


# =============================================================================
# GALLERY
# =============================================================================

@bp.route('/game/<int:game_id>/gallery', methods=['GET'])
def get_gallery(game_id):
    """
    Get gallery data for a game.

    Admin sees all uploads. Teams see only accepted uploads (after game ends).
    """
    game = Game.query.get_or_404(game_id)

    is_admin = _is_admin_request()

    if is_admin:
        # Admin sees everything
        uploads = MediaUpload.query.filter_by(
            game_id=game_id,
            upload_status='complete',
        ).order_by(MediaUpload.created_at.desc()).all()
    else:
        # Teams only see accepted uploads, and only after game ends
        if not game.is_finished and not game.is_gallery_public:
            return jsonify({'success': False, 'error': 'Gallery not available yet'}), 403

        uploads = MediaUpload.query.filter_by(
            game_id=game_id,
            upload_status='complete',
            audit_status='accepted',
        ).order_by(MediaUpload.created_at.desc()).all()

    # Optional filters
    team_filter = request.args.get('team_id', type=int)
    round_filter = request.args.get('round_id', type=int)

    if team_filter:
        uploads = [u for u in uploads if u.team_id == team_filter]
    if round_filter:
        uploads = [u for u in uploads if u.round_id == round_filter]

    return jsonify({
        'success': True,
        'count': len(uploads),
        'uploads': [{
            'id': u.id,
            'team_id': u.team_id,
            'team_name': u.team.name,
            'round_id': u.round_id,
            'round_name': u.round.name,
            'question_id': u.question_id,
            'file_type': u.file_type,
            'storage_url': u.storage_url,
            'audit_status': u.audit_status,
            'created_at': u.created_at.isoformat() if u.created_at else None,
        } for u in uploads],
    })


# =============================================================================
# CHAT
# =============================================================================

@bp.route('/game/<int:game_id>/chats', methods=['GET'])
@admin_required_api
def get_chat_threads(game_id):
    """Get all chat threads for a game (admin inbox view)."""
    game = Game.query.get_or_404(game_id)

    # Get distinct teams that have messages
    from sqlalchemy import func as sqla_func
    threads = db.session.query(
        ChatMessage.team_id,
        sqla_func.max(ChatMessage.created_at).label('last_message_at'),
        sqla_func.count(ChatMessage.id).filter(
            ChatMessage.is_read == False,
            ChatMessage.sender_type == 'team',
        ).label('unread_count'),
    ).filter_by(game_id=game_id).group_by(ChatMessage.team_id).order_by(
        sqla_func.max(ChatMessage.created_at).desc()
    ).all()

    result = []
    for team_id, last_message_at, unread_count in threads:
        team = Team.query.get(team_id)
        last_msg = ChatMessage.query.filter_by(
            game_id=game_id, team_id=team_id
        ).order_by(ChatMessage.created_at.desc()).first()

        result.append({
            'team_id': team_id,
            'team_name': team.name if team else 'Unknown',
            'last_message': last_msg.message_text[:100] if last_msg else '',
            'last_message_at': last_message_at.isoformat() if last_message_at else None,
            'unread_count': unread_count,
        })

    return jsonify({'success': True, 'threads': result})


@bp.route('/game/<int:game_id>/chat/<int:team_id>', methods=['GET'])
def get_chat_messages(game_id, team_id):
    """Get chat messages between admin and a team."""
    is_admin = _is_admin_request()
    if not is_admin and not current_user.is_authenticated:
        return jsonify({'success': False, 'error': 'Not authenticated'}), 401

    # Verify access
    if not is_admin:
        user_team_id = int(current_user.get_id().split('_')[1])
        if user_team_id != team_id:
            return jsonify({'success': False, 'error': 'Access denied'}), 403

    messages = ChatMessage.query.filter_by(
        game_id=game_id, team_id=team_id
    ).order_by(ChatMessage.created_at.asc()).all()

    # Mark as read if admin is viewing
    if is_admin:
        unread = ChatMessage.query.filter_by(
            game_id=game_id, team_id=team_id, sender_type='team', is_read=False
        ).all()
        for msg in unread:
            msg.is_read = True
        db.session.commit()

    return jsonify({
        'success': True,
        'messages': [{
            'id': m.id,
            'sender_type': m.sender_type,
            'message_text': m.message_text,
            'is_read': m.is_read,
            'created_at': m.created_at.isoformat() if m.created_at else None,
        } for m in messages],
    })


@bp.route('/game/<int:game_id>/chat/<int:team_id>', methods=['POST'])
def send_chat_message(game_id, team_id):
    """Send a chat message (works for both admin and team)."""
    is_admin = _is_admin_request()
    if not is_admin and not current_user.is_authenticated:
        return jsonify({'success': False, 'error': 'Not authenticated'}), 401
    if not is_admin:
        user_team_id = int(current_user.get_id().split('_')[1])
        if user_team_id != team_id:
            return jsonify({'success': False, 'error': 'Access denied'}), 403

    data = request.get_json()
    message_text = data.get('message', '').strip()

    if not message_text:
        return jsonify({'success': False, 'error': 'Empty message'}), 400

    if len(message_text) > 2000:
        return jsonify({'success': False, 'error': 'Message too long (max 2000 chars)'}), 400

    sender_type = 'admin' if is_admin else 'team'

    msg = ChatMessage(
        game_id=game_id,
        team_id=team_id,
        sender_type=sender_type,
        message_text=message_text,
    )
    db.session.add(msg)
    db.session.commit()

    # Emit socket event for real-time delivery
    try:
        from app import socketio
        msg_data = {
            'id': msg.id,
            'game_id': game_id,
            'team_id': team_id,
            'sender_type': sender_type,
            'message_text': message_text,
            'created_at': msg.created_at.isoformat(),
        }

        if sender_type == 'team':
            # Send to admin room
            socketio.emit('chat_message', msg_data, room=f'admin_{game_id}')
        else:
            # Send to game room (team will filter by their ID)
            socketio.emit('chat_reply', msg_data, room=f'game_{game_id}')
    except Exception:
        pass

    return jsonify({'success': True, 'message_id': msg.id})


@bp.route('/game/<int:game_id>/chat/unread-count', methods=['GET'])
def get_unread_count(game_id):
    """Get unread message count (for badge display)."""
    is_admin = _is_admin_request()
    if not is_admin and not current_user.is_authenticated:
        return jsonify({'success': False, 'error': 'Not authenticated'}), 401

    if is_admin:
        # Count all unread messages from teams in this game
        count = ChatMessage.query.filter_by(
            game_id=game_id, sender_type='team', is_read=False
        ).count()
    else:
        # Count unread messages from admin to this team
        team_id = int(current_user.get_id().split('_')[1])
        count = ChatMessage.query.filter_by(
            game_id=game_id, team_id=team_id, sender_type='admin', is_read=False
        ).count()

    return jsonify({'success': True, 'unread_count': count})
