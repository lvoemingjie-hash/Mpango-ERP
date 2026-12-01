import {beforeEach,expect,it,vi} from 'vitest';
import {render,screen,waitFor} from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import {MemoryRouter} from 'react-router-dom';
import {StockAdjustmentPage} from '@/pages/inventory/StockAdjustmentPage';
import {useAuthStore} from '@/stores/authStore';

const mocks=vi.hoisted(()=>({getStocks:vi.fn(),getAdjustmentRequests:vi.fn(),getAdjustmentPolicy:vi.fn(),getAdjustmentSnapshot:vi.fn(),submitAdjustment:vi.fn(),decideAdjustment:vi.fn()}));
vi.mock('@/services/inventoryService',()=>({inventoryService:mocks}));
const row={id:'r1',requester_id:'employee',sellable_unit_id:'s1',delta:'-5.00',version:1,policy_version:1,status:'pending',result:null,
  payload:{sku_id:'s1',sku_code:'BOX',unit:'box',package_quantity:'12.000',reason:'Damaged stock',reason_kind:'loss'}};
beforeEach(()=>{vi.clearAllMocks();window.history.replaceState({},'','/');
  useAuthStore.setState({user:{id:'owner',email:'owner@example.com',full_name:'Owner',tenant_id:'tenant',tenant_schema:'t_tenant',roles:['admin'],permissions:[],is_owner:true}});
  mocks.getStocks.mockResolvedValue({data:{data:{items:[{sku_id:'s1',sku_code:'BOX',sku_name:'Box product'}]}}});
  mocks.getAdjustmentPolicy.mockResolvedValue({policy_version: 1, approver_ids: []});
  mocks.getAdjustmentRequests.mockResolvedValue({items:[row],can_approve:true});
  mocks.getAdjustmentSnapshot.mockResolvedValue({sku_id:'s1',sku_code:'BOX',unit:'box',package_quantity:'12.000',
    quantity_on_hand:'100.00',quantity_reserved:'80.00',stock_revision:8,policy_version:3});
  mocks.submitAdjustment.mockResolvedValue({id:'new',status:'pending'});
  mocks.decideAdjustment.mockResolvedValue({...row,status:'approved_applied'});
});

it('submits an unchanged decimal string and explicit snapshots, never the old endpoint',async()=>{
  render(<MemoryRouter><StockAdjustmentPage/></MemoryRouter>);
  await userEvent.selectOptions(await screen.findByLabelText('Product'),'s1');
  await userEvent.click(screen.getByRole('button',{name:'Load current stock snapshot'}));
  await screen.findByText(/Unit: box/);
  await userEvent.type(screen.getByLabelText('Signed quantity'),'-5.00');
  await userEvent.type(screen.getByLabelText('Reason'),'Damaged stock');
  await userEvent.click(screen.getByRole('button',{name:'Submit for approval'}));
  await waitFor(()=>expect(mocks.submitAdjustment).toHaveBeenCalledOnce());
  expect(mocks.submitAdjustment).toHaveBeenCalledWith({sellable_unit_id:'s1',quantity_delta:'-5.00',reason_kind:'correction',reason:'Damaged stock',
    expected_stock_revision:8,expected_policy_version:3},expect.any(String),false);
  expect(await screen.findByRole('status')).toHaveTextContent('Stock is unchanged until approval');
});

it('never offers self approval, including to Owner',async()=>{
  mocks.getAdjustmentRequests.mockResolvedValue({items:[{...row,requester_id:'owner'}],can_approve:true});
  render(<MemoryRouter><StockAdjustmentPage/></MemoryRouter>);
  await screen.findByText(/You cannot approve your own request[.]/);
  expect(screen.queryByRole('button',{name:'Approve'})).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole('button',{name:'Withdraw'}));
  await waitFor(()=>expect(mocks.decideAdjustment).toHaveBeenCalledWith(expect.objectContaining({id:'r1'}),'withdraw',expect.any(String),''));
});

it('does not offer approval merely because a job has the capability',async()=>{
  mocks.getAdjustmentRequests.mockResolvedValue({items:[row],can_approve:false});
  render(<MemoryRouter><StockAdjustmentPage/></MemoryRouter>);
  await screen.findByText('Damaged stock');
  expect(screen.queryByRole('button',{name:'Approve'})).not.toBeInTheDocument();
});

it('retains a stale failure and does not automatically retry or recalculate',async()=>{
  mocks.decideAdjustment.mockRejectedValue(new Error('STOCK_CHANGED'));
  render(<MemoryRouter><StockAdjustmentPage/></MemoryRouter>);
  await userEvent.click(await screen.findByRole('button',{name:'Approve'}));
  expect(await screen.findByRole('alert')).toHaveTextContent('No automatic retry');
  expect(mocks.decideAdjustment).toHaveBeenCalledOnce();
  expect(mocks.getAdjustmentSnapshot).not.toHaveBeenCalled();
});

it('does not expose explicit Owner direct mode to a named employee approver',async()=>{
  useAuthStore.setState({user:{id:'employee2',email:'employee@example.com',full_name:'Employee',tenant_id:'tenant',tenant_schema:'t_tenant',
    roles:['staff_warehouse'],permissions:['inventory:adjustments:read','inventory:adjustments:request','inventory:adjustments:approve'],staff_state:'active',is_owner:false}});
  render(<MemoryRouter><StockAdjustmentPage/></MemoryRouter>);
  await screen.findByText('Damaged stock');
  expect(screen.queryByLabelText(/Explicit Owner direct/)).not.toBeInTheDocument();
});

it('requires a genuine rejection reason and retains it with the same decision key after an unknown result',async()=>{
  mocks.decideAdjustment.mockRejectedValue(new Error('unknown'));
  render(<MemoryRouter><StockAdjustmentPage/></MemoryRouter>);
  const reject=await screen.findByRole('button',{name:'Reject'});
  expect(reject).toBeDisabled();
  await userEvent.type(screen.getByLabelText('Rejection reason for BOX'),'  Count needs verification  ');
  await userEvent.click(reject);
  await screen.findByRole('alert');
  const first=mocks.decideAdjustment.mock.calls[0];
  expect(first[3]).toBe('Count needs verification');
  expect(screen.getByLabelText('Rejection reason for BOX')).toBeDisabled();
  await userEvent.click(screen.getByRole('button',{name:'Reject'}));
  await waitFor(()=>expect(mocks.decideAdjustment).toHaveBeenCalledTimes(2));
  expect(mocks.decideAdjustment.mock.calls[1]).toEqual(first);
});


it.each([
  [[], 'No other approver is configured'],
  [['a'], 'One other approver is configured'],
  [['a', 'b'], 'Multiple other approvers are configured'],
])('shows Owner the configured approver count without changing eligibility (%j)', async (ids, message) => {
  mocks.getAdjustmentPolicy.mockResolvedValue({ policy_version: 1, approver_ids: ids });
  mocks.getAdjustmentRequests.mockResolvedValue({ items: [{ ...row, requester_id: 'owner' }], can_approve: true });
  render(<MemoryRouter><StockAdjustmentPage /></MemoryRouter>);
  expect(await screen.findByText(new RegExp(message))).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'Approve' })).not.toBeInTheDocument();
});

it('does not ask for an approver directory on behalf of a non-Owner requester', async () => {
  useAuthStore.setState({ user: { ...useAuthStore.getState().user!, id: 'employee', is_owner: false,
    staff_state: 'active', permissions: ['inventory:adjustments:request'] } });
  render(<MemoryRouter><StockAdjustmentPage /></MemoryRouter>);
  expect(await screen.findByText(/Contact the Owner to confirm who can approve/)).toBeInTheDocument();
  expect(mocks.getAdjustmentPolicy).not.toHaveBeenCalled();
});


it('shows the backend no-eligible-approver refusal without claiming an adjustment was made', async () => {
  mocks.submitAdjustment.mockRejectedValueOnce({ isAxiosError: true, response: {
    status: 409, data: { code: 'NO_ELIGIBLE_APPROVER' },
  } });
  render(<MemoryRouter><StockAdjustmentPage /></MemoryRouter>);
  await userEvent.selectOptions(await screen.findByLabelText('Product'), 's1');
  await userEvent.click(screen.getByRole('button', { name: 'Load current stock snapshot' }));
  await screen.findByText(/Unit: box/);
  await userEvent.type(screen.getByLabelText('Signed quantity'), '5');
  await userEvent.type(screen.getByLabelText('Reason'), 'Opening stock');
  await userEvent.click(screen.getByRole('button', { name: 'Submit for approval' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('No eligible approver is available. Stock was not changed.');
  expect(screen.queryByText(/Request submitted/)).not.toBeInTheDocument();
});
