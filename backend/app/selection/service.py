from datetime import UTC, date, datetime, time, timedelta
import time as clock
import unicodedata
from urllib.parse import parse_qsl, urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.security.scoped_tokens import Principal
from app.selection.candidate_progress import candidate_progress
from app.selection.models import Candidate, CollectionSubmission, Group, NativeAttributeBackfill, NativeCollectionJob, SelectionBasicItem, SelectionItem, SelectionRun, SelectionSchedule, Strategy, READY_GROUP_ID, SOURCE_GROUP_ID
from app.selection.candidate_context import contexts_for_items, legacy_contexts, possible_legacy_date_match
from app.selection.repository import Repository
from app.selection.schemas import CandidateCreate, SourceDecision, StrategyCreate, StrategyUpdate
from app.sourcing.models import SourceMatch, SourceOffer
from app.sourcing.ledger import observe


class DomainError(Exception):
    def __init__(self, status: int, message: str):
        self.status = status
        self.message = message
        super().__init__(message)


def name_key(value: str) -> str:
    return unicodedata.normalize("NFKC", value).strip().casefold()


def accessible(principal: Principal, group_id: str) -> bool:
    return principal.groups is None or group_id in principal.groups


def candidate_read(row: Candidate, overview: dict | None = None) -> dict:
    return {
        "candidateId": row.id, "platform": row.platform, "productId": row.product_id,
        "categoryPath": row.category_path, "groupId": row.group_id,
        "sourceStatus": row.source_status, "sourceReference": row.source_reference,
        "sourceNote": row.source_note, "selectedAt": row.selected_at, "updatedAt": row.updated_at,
        **(overview or {"imageUrl": None, "basicState": "not_requested", "basicData": None, "basicErrorCode": None}),
    }


def basic_summary(data):
    """Expose only the two fields used by the candidate pool."""
    if not isinstance(data, dict):
        return None
    result = {}
    date = data.get('first_on_shelf_time')
    if isinstance(date, str):
        result['first_on_shelf_time'] = date
    rate = data.get('bad_comment_rate')
    value = rate.get('value') if isinstance(rate, dict) else None
    if isinstance(value, dict):
        result['bad_comment_rate'] = {'value': {'value': value.get('value'), 'unit': value.get('unit')}}
    return result or None


def public_image(value):
    """Apply the Worker image projection rules to older selection records too."""
    if not isinstance(value, str):
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.scheme not in {'https', 'http'} or not parsed.hostname or parsed.username or parsed.password
                or parsed.fragment or any(key.lower() in {'cookie', 'token', 'mstoken', 'a_bogus',
                       'authorization', 'sessionid', 'verifyfp', 'fp', '_lid'} for key, _ in parse_qsl(parsed.query))):
            return None
    except ValueError:
        return None
    return value


def strategy_read(row: Strategy) -> dict:
    return {"strategyId": row.id, "name": row.name, "conditions": row.conditions,
            "targetGroupId": row.target_group_id or READY_GROUP_ID, "autoWriteback": row.auto_writeback,
            "enabled": row.enabled, "version": row.version, "createdAt": row.created_at,
            "updatedAt": row.updated_at}


class SelectionService:
    def __init__(self, session: Session):
        self.session = session
        self.repo = Repository(session)

    def candidate_views(self, rows: list[Candidate], principal: Principal) -> list[dict]:
        """Join already-authorized candidates to existing selection results in batches."""
        if not rows:
            return []
        ids = {row.product_id for row in rows if row.platform == 'douyin'}
        overviews = {product_id: {'imageUrl': None, 'basicState': 'not_requested', 'basicData': None, 'basicErrorCode': None}
                     for product_id in ids}
        if ids:
            image = SelectionItem.rank_data['product_info']['image_url'].as_string()
            images = select(SelectionItem.product_id, image.label('url'), func.row_number().over(
                partition_by=SelectionItem.product_id,
                order_by=(SelectionItem.created_at.desc(), SelectionItem.id.desc())).label('position')
            ).where(SelectionItem.product_id.in_(ids), image.is_not(None), image != '').subquery()
            for product_id, url in self.session.execute(select(images.c.product_id, images.c.url)
                                                         .where(images.c.position == 1)):
                overviews[product_id]['imageUrl'] = public_image(url)

            basics = select(SelectionBasicItem.product_id, SelectionBasicItem.state, SelectionBasicItem.data, SelectionBasicItem.error_code,
                func.row_number().over(partition_by=SelectionBasicItem.product_id,
                    order_by=(SelectionBasicItem.created_at.desc(), SelectionBasicItem.id.desc())).label('position')
            ).where(SelectionBasicItem.product_id.in_(ids)).subquery()
            seen = set()
            for product_id, state, data, error in self.session.execute(select(basics.c.product_id, basics.c.state, basics.c.data, basics.c.error_code)
                                                                   .where(basics.c.position == 1)):
                seen.add(product_id)
                overviews[product_id]['basicState'] = state
                overviews[product_id]['basicData'] = basic_summary(data) if state == 'success' else None
                overviews[product_id]['basicErrorCode'] = error if state == 'failed' else None

            # Before on-demand requests existed, successful basic data lived
            # only on the rank item. Preserve its visibility for older results.
            remaining = ids - seen
            if remaining:
                previous = select(SelectionItem.product_id, SelectionItem.basic_data,
                    func.row_number().over(partition_by=SelectionItem.product_id,
                        order_by=(SelectionItem.created_at.desc(), SelectionItem.id.desc())).label('position')
                ).where(SelectionItem.product_id.in_(remaining), SelectionItem.basic_state == 'success',
                        SelectionItem.basic_data.is_not(None)).subquery()
                for product_id, data in self.session.execute(select(previous.c.product_id, previous.c.basic_data)
                                                              .where(previous.c.position == 1)):
                    overviews[product_id]['basicState'] = 'success'
                    overviews[product_id]['basicData'] = basic_summary(data)
        historical = legacy_contexts(self.session, rows)
        collections, native_collections = {}, {}
        if principal.has('collection.read'):
            collections = {row.candidate_id: row for row in self.session.scalars(select(CollectionSubmission).where(
                CollectionSubmission.candidate_id.in_([candidate.id for candidate in rows]))).all()}
            from app.selection.native_collector import collection_views
            native_collections = collection_views(self.session, [candidate.id for candidate in rows])
        row_ids = [row.id for row in rows]
        offer_counts = dict(self.session.execute(select(SourceOffer.candidate_id, func.count(SourceOffer.id))
                            .where(SourceOffer.candidate_id.in_(row_ids)).group_by(SourceOffer.candidate_id)).all())
        chosen_counts = dict(self.session.execute(select(SourceMatch.candidate_id, func.count(SourceMatch.id))
                             .where(SourceMatch.candidate_id.in_(row_ids), SourceMatch.selected.is_(True))
                             .group_by(SourceMatch.candidate_id)).all())
        output = []
        for row in rows:
            overview = dict(overviews.get(row.product_id) or {
                'imageUrl': None, 'basicState': 'not_requested', 'basicData': None, 'basicErrorCode': None,
            })
            overview['selectionContext'] = row.selection_context or historical.get(row.id)
            overview['sourcing'] = {'offerCount': offer_counts.get(row.id, 0), 'selectedCount': chosen_counts.get(row.id, 0)}
            collection = collections.get(row.id)
            overview['collection'] = ({'candidateId': collection.candidate_id, 'state': collection.state, 'itemStatus': collection.item_status,
                'taskId': collection.collector_task_id, 'productLibraryId': collection.product_library_id,
                'errorCode': collection.error_code, 'message': collection.message, 'relayMode': collection.relay_mode, 'browserId': collection.browser_id,
                'browserName': collection.browser_name, 'updatedAt': collection.updated_at} if collection else None)
            native = native_collections.get(row.id)
            if native:
                overview['collection'], overview['captureTitle'], main_image = native
                if main_image:
                    overview['imageUrl'] = public_image(main_image)
            output.append(candidate_read(row, overview))
        if principal.has('collection.read'):
            statuses = candidate_progress(self.session, rows, {item['candidateId']:item['collection'] for item in output})
            for item in output:
                item.update(statuses[item['candidateId']])
        return output

    def candidate_view(self, row: Candidate, principal: Principal) -> dict:
        return self.candidate_views([row], principal)[0]

    def selected_context(self, principal: Principal, product_id: str, run_id: str) -> dict:
        if not principal.has('selection.read'):
            raise DomainError(403, '需要选品结果读取权限')
        run = self.session.get(SelectionRun, run_id)
        if run is None or (principal.groups is not None and run.target_group_id not in principal.groups):
            raise DomainError(404, '选品任务不存在')
        item = self.session.scalar(select(SelectionItem).where(
            SelectionItem.run_id == run_id, SelectionItem.product_id == product_id))
        if item is None:
            raise DomainError(422, '该商品不在指定选品结果中')
        context = contexts_for_items(self.session, [item], source='selected').get(item.id)
        if context is None:
            raise DomainError(422, '该选品记录的筛选条件不可用')
        return context

    def commit(self, *, created=None):
        try:
            if created is not None:
                observe(self.session, created)
            self.session.commit()
        except IntegrityError:
            self.session.rollback()
            raise DomainError(409, "名称或商品已存在") from None

    def group(self, principal: Principal, group_id: str) -> Group:
        row = self.repo.group(group_id)
        if row is None or not accessible(principal, group_id):
            raise DomainError(404, "分组不存在")
        return row

    def candidate(self, principal: Principal, candidate_id: str, *, lock: bool = False, snapshot: bool = False) -> Candidate:
        statement = select(Candidate).where(Candidate.id == candidate_id)
        if lock:
            statement = statement.with_for_update().execution_options(populate_existing=True)
        elif snapshot:
            # A page can read several tables. Keep one consistent view without blocking
            # receipts. Never change the isolation of a caller's existing transaction.
            if not self.session.in_transaction() and self.session.get_bind().dialect.name == 'postgresql':
                self.session.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY'))
            statement = statement.execution_options(populate_existing=True)
        row = self.session.scalar(statement)
        if row is None or not accessible(principal, row.group_id):
            raise DomainError(404, "候选商品不存在")
        return row

    def groups(self, principal: Principal):
        from app.ledger_rules import category_groups
        show_rules = self.session.info.get('shared_ledger') and not category_groups(self.session)
        result = []
        for row, count in self.repo.groups(principal.groups):
            item = dict(groupId=row.id, name=row.name, purpose=row.purpose, productCount=count)
            if show_rules:
                item.update(ledgerRule=row.ledger_rule, ledgerWindow=row.ledger_window)
            result.append(item)
        return result

    def _binding(self, rule, window):
        from app.ledger_rules import group_rules
        if not self.session.info.get('shared_ledger'):
            if rule is not None or window is not None:
                raise DomainError(409, '任务模板尚未启用')
            return None
        rules = group_rules(self.session)
        if rule not in rules or window is not None and rules[rule][2] != 'entry':
            raise DomainError(422, '请明确选择任务模板或不登记，窗口只配置在入口组')
        return rule

    def bind_group(self, principal, group_id, rule, window):
        if not principal.master or not self.session.info.get('shared_ledger'):
            raise DomainError(403, '需要管理员配置任务登记')
        row = self.session.get(Group, group_id, with_for_update=True)
        if not row:
            raise DomainError(404, '分组不存在')
        row.ledger_rule, row.ledger_window = self._binding(rule, window), window
        self.commit()
        self.session.refresh(row)
        return dict(groupId=row.id, ledgerRule=row.ledger_rule, ledgerWindow=row.ledger_window)

    def create_group(self, principal: Principal, name: str, purpose: str, rule=None, window=None):
        if principal.groups is not None:
            raise DomainError(403, "限定分组的 Token 不能创建分组")
        row = Group(id=str(uuid4()), name=name, name_key=name_key(name), purpose=purpose,
                    ledger_rule=self._binding(rule or ('off' if self.session.info.get('shared_ledger') else None), window),
                    ledger_window=window,
                    created_at=int(clock.time()))
        self.session.add(row)
        self.commit()
        return {"groupId": row.id, "name": row.name, "purpose": row.purpose, "productCount": 0}

    def rename_group(self, principal: Principal, group_id: str, name: str):
        row = self.group(principal, group_id)
        row.name, row.name_key = name, name_key(name)
        self.commit()
        count = self.session.scalar(select(func.count()).select_from(Candidate).where(Candidate.group_id == row.id)) or 0
        return {"groupId": row.id, "name": row.name, "purpose": row.purpose, "productCount": count}

    def delete_group(self, principal: Principal, group_id: str):
        row = self.session.scalar(select(Group).where(Group.id == group_id).with_for_update())
        if row is None or not accessible(principal, group_id):
            raise DomainError(404, '分组不存在')
        count = self.session.scalar(select(func.count()).select_from(Candidate).where(Candidate.group_id == row.id))
        if count:
            raise DomainError(409, "分组内还有商品，请先移动商品")
        assigned = self.session.scalar(select(Strategy.id).where(Strategy.deleted_at.is_(None),
            func.coalesce(Strategy.target_group_id, READY_GROUP_ID) == row.id).limit(1))
        if assigned:
            raise DomainError(409, '分组仍被选品策略使用，请先调整策略')
        active = self.session.scalar(select(SelectionRun.id).where(SelectionRun.target_group_id == row.id,
            (SelectionRun.state.in_(('queued', 'running'))) |
            (SelectionRun.writeback_state.in_(('pending', 'running', 'partial')))).limit(1))
        if active:
            raise DomainError(409, '分组仍有未完成的选品入池任务')
        self.session.delete(row)
        self.commit()

    def candidates(self, principal: Principal, group_id: str | None, today: bool, offset: int, limit: int,
                   selected_date: date | None = None, ranking_date: date | None = None, capture_incomplete=False):
        if capture_incomplete and not principal.has('collection.read'):
            raise DomainError(403, '需要采集结果读取权限')
        if group_id is not None:
            self.group(principal, group_id)
        start = end = None
        zone = ZoneInfo("Asia/Shanghai")
        day = selected_date or (datetime.now(zone).date() if today else None)
        if day is not None:
            try:
                start = int(datetime.combine(day, time.min, zone).astimezone(UTC).timestamp())
                end = int(datetime.combine(day + timedelta(days=1), time.min, zone).astimezone(UTC).timestamp())
            except (OverflowError, ValueError):
                raise DomainError(422, "日期超出范围") from None
        legacy_ids = []
        if ranking_date is not None:
            if self.session.get_bind().dialect.name == 'postgresql':
                # Concurrent date requests otherwise start multiple parallel
                # hash workers each and exhaust Docker's shared memory.
                # This only affects this transaction, not the server or Worker.
                self.session.execute(text('SET LOCAL max_parallel_workers_per_gather = 0'))
            # Use the same authorized scope and historical projection as the displayed rows.
            unlinked = self.session.scalars(self.repo.candidate_scope(principal.groups, group_id, start, end)
                .where(Candidate.platform == 'douyin', Candidate.selection_context.is_(None),
                       possible_legacy_date_match(ranking_date.isoformat()))).yield_per(500)
            def process(batch):
                for candidate_id, context in legacy_contexts(self.session, batch).items():
                    actual = context.get('actualDateRange') or {}
                    try:
                        begin = date.fromisoformat(actual['beginDate'][:10].replace('/', '-'))
                        end_date = date.fromisoformat(actual['endDate'][:10].replace('/', '-'))
                    except (KeyError, TypeError, ValueError):
                        continue
                    if begin <= ranking_date <= end_date:
                        legacy_ids.append(candidate_id)
            batch = []
            for candidate in unlinked:
                batch.append(candidate)
                if len(batch) == 500:
                    process(batch)
                    batch = []
            if batch:
                process(batch)
        rows, total = self.repo.candidates(principal.groups, group_id, start, end, offset, limit,
                                           ranking_date.isoformat() if ranking_date else None, legacy_ids, capture_incomplete)
        return {"items": self.candidate_views(rows, principal), "total": total, "offset": offset, "limit": limit}

    def create_candidate(self, principal: Principal, body: CandidateCreate):
        group = self.group(principal, str(body.group_id) if body.group_id else SOURCE_GROUP_ID)
        now = int(clock.time())
        row = Candidate(id=str(uuid4()), platform=body.platform, product_id=body.product_id,
                        category_path=body.category_path, group_id=group.id, source_status="pending",
                        selection_context=(self.selected_context(principal, body.product_id, str(body.selection_run_id))
                                           if body.selection_run_id else None),
                        selected_at=now, updated_at=now)
        self.session.add(row)
        from app.reporting.events import item_result
        item_result(self.session, row, 'candidate.created', 'candidate:'+row.id)
        self.commit(created=row)
        return self.candidate_view(row, principal)

    def set_candidate_selection(self, principal: Principal, candidate_id: str, run_id: str):
        row = self.candidate(principal, candidate_id, lock=True)
        row.selection_context = self.selected_context(principal, row.product_id, run_id)
        row.updated_at = int(clock.time())
        self.commit()
        return self.candidate_view(row, principal)

    def delete_candidate(self, principal: Principal, candidate_id: str):
        row = self.candidate(principal, candidate_id, lock=True)
        supplement = self.session.get(NativeAttributeBackfill, row.id, with_for_update=True)
        if supplement is not None and supplement.state == 'running':
            raise DomainError(409, '商品正在补齐属性，暂不能删除')
        from app.sourcing.models import SourcingTransfer
        transfer = self.session.scalar(select(SourcingTransfer).where(
            SourcingTransfer.candidate_id == candidate_id).with_for_update())
        if transfer is not None and not transfer.product_id:
            raise DomainError(409, '商品正在转入商品库，暂不能删除')
        group = self.session.get(Group, row.group_id)
        if (transfer is not None and transfer.product_id) or row.source_status == 'rejected' or (group is not None and group.name in ('已淘汰', '无货源')):
            from app.selection.writeback import mark_terminal
            reason = 'transferred' if transfer is not None and transfer.product_id else ('rejected' if row.source_status == 'rejected' else 'discarded')
            mark_terminal(self.session, row.platform, row.product_id, reason)
        native = self.session.scalar(select(NativeCollectionJob).where(
            NativeCollectionJob.candidate_id == row.id).with_for_update())
        if native is not None:
            if native.state != 'completed' or native.item_status not in {'saved', 'skipped', 'failed'}:
                raise DomainError(409, '采集尚未结束或结果待确认，暂不能删除')
            self.session.delete(native)
            self.session.flush()
        submission = self.session.scalar(select(CollectionSubmission).where(
            CollectionSubmission.candidate_id == row.id).with_for_update())
        if submission is not None:
            if submission.state != 'completed' or submission.item_status not in {'saved', 'exists', 'skipped', 'failed'}:
                raise DomainError(409, '采集尚未结束或结果待确认，暂不能删除')
            # The collector and product library keep their own records. Remove
            # only this candidate's completed local handoff association.
            self.session.delete(submission)
            self.session.flush()
        observe(self.session, row, deleted=True)
        self.session.delete(row)
        self.commit()

    def decide_source(self, principal: Principal, candidate_id: str, body: SourceDecision):
        row = self.candidate(principal, candidate_id, lock=True)
        from app.selection.writeback import clear_reversible_terminal, mark_terminal
        if body.status == 'rejected':
            mark_terminal(self.session, row.platform, row.product_id, 'rejected')
        elif row.source_status == 'rejected':
            clear_reversible_terminal(self.session, row.platform, row.product_id)
        row.source_status = body.status
        row.source_reference = body.reference
        row.source_note = body.note
        row.updated_at = int(clock.time())
        observe(self.session, row, decision=body.status)
        self.commit()
        return self.candidate_view(row, principal)

    def move_candidate(self, principal: Principal, candidate_id: str, group_id: str, *, audit=None):
        row = self.candidate(principal, candidate_id, lock=True)
        target = self.group(principal, group_id)
        # Serialize changes in scope with an attribute-only worker's report.
        self.session.get(NativeAttributeBackfill, row.id, with_for_update=True)
        old = self.session.get(Group, row.group_id)
        from app.selection.writeback import clear_reversible_terminal, mark_terminal
        if target.name in ('已淘汰', '无货源'):
            mark_terminal(self.session, row.platform, row.product_id, 'no_source' if target.name == '无货源' else 'discarded')
        elif old is not None and old.name in ('已淘汰', '无货源') and row.source_status != 'rejected':
            clear_reversible_terminal(self.session, row.platform, row.product_id)
        row.group_id = target.id
        row.updated_at = int(clock.time())
        previous = old.id if old is not None else None
        ledger_id = None
        if previous and previous != target.id:
            ledger_id = observe(self.session, row, previous=previous)
        self.commit()
        if audit is not None:
            audit.update(previous_group_id=previous, group_id=group_id, ledger_task_id=ledger_id)
        return self.candidate_view(row, principal)

    @staticmethod
    def allow_strategies(principal: Principal):
        if principal.groups is not None:
            raise DomainError(403, "限定分组的 Token 暂不能管理策略")

    def strategies(self, principal: Principal, target_group_id=None):
        if target_group_id is not None:
            self.group(principal, target_group_id)
        return [strategy_read(row) for row in self.repo.strategies()
                if accessible(principal, row.target_group_id or READY_GROUP_ID)
                and (target_group_id is None or (row.target_group_id or READY_GROUP_ID) == target_group_id)]

    def strategy(self, principal: Principal, strategy_id: str, *, lock=False):
        query = select(Strategy).where(Strategy.id == strategy_id, Strategy.deleted_at.is_(None))
        if lock:
            query = query.with_for_update().execution_options(populate_existing=True)
        row = self.session.scalar(query)
        if row is None or not accessible(principal, row.target_group_id or READY_GROUP_ID):
            raise DomainError(404, '选品策略不存在')
        return row

    @staticmethod
    def validate_auto_writeback(conditions, enabled):
        if enabled and (conditions.ai_criteria or conditions.bad_comment_rate_max is not None
                        or conditions.first_on_shelf_after is not None):
            raise DomainError(422, '自动入池只支持已执行的筛选条件，请先移除未自动判断的条件')

    def create_strategy(self, principal: Principal, body: StrategyCreate):
        target = self.group(principal, str(body.target_group_id) if body.target_group_id else READY_GROUP_ID)
        self.validate_auto_writeback(body.conditions, body.auto_writeback)
        now = int(clock.time())
        row = Strategy(id=str(uuid4()), name=body.name, name_key=name_key(body.name),
                       conditions=body.conditions.model_dump(mode="json", by_alias=True),
                       target_group_id=target.id, auto_writeback=body.auto_writeback,
                       enabled=body.enabled, version=1, created_at=now, updated_at=now)
        self.session.add(row)
        self.commit()
        return strategy_read(row)

    def delete_strategy(self, principal: Principal, strategy_id: str):
        row = self.strategy(principal, strategy_id, lock=True)
        now = int(clock.time())
        self.session.execute(update(SelectionSchedule).where(SelectionSchedule.strategy_id == row.id)
            .values(enabled=False, next_run_at=None, updated_at=now))
        row.enabled = False
        row.name_key = None
        row.target_group_id = None
        row.deleted_at = row.updated_at = now
        self.commit()

    def update_strategy(self, principal: Principal, strategy_id: str, body: StrategyUpdate):
        row = self.strategy(principal, strategy_id, lock=True)
        if row.version != body.expected_version:
            raise DomainError(409, "策略已更新，请刷新后重试")
        target_id = (str(body.target_group_id) if body.target_group_id else READY_GROUP_ID) if 'target_group_id' in body.model_fields_set else (row.target_group_id or READY_GROUP_ID)
        target = self.group(principal, target_id)
        auto = body.auto_writeback if 'auto_writeback' in body.model_fields_set else row.auto_writeback
        self.validate_auto_writeback(body.conditions, auto)
        row.name, row.name_key = body.name, name_key(body.name)
        row.conditions = body.conditions.model_dump(mode="json", by_alias=True)
        row.target_group_id, row.auto_writeback = target.id, auto
        row.enabled = body.enabled
        row.version += 1
        row.updated_at = int(clock.time())
        self.commit()
        return strategy_read(row)
