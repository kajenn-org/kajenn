export class Logic {
    async loadReasons(node) {
        try {
            const reasons = await this.page.rpc.call('data', 'adjustment_reasons', {});
            node.SET('warehouse.reasons', reasons);
        } catch (error) {
            node.SET('warehouse.reasons', `Refused: ${error.code ?? error.message}`);
        }
    }
}
